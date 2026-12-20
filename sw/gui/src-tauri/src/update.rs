//! Firmware update, owned by the native core: the loaded ELF's image written
//! through the device's ROM bootloader, a USB DFU device the firmware restarts
//! into on request. The steps run against a [`Board`], so the flow is tested
//! with no device.

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use pcs_proto::shared::envelope::Payload;
use tauri::{AppHandle, Emitter, Manager};

use crate::firmware::FirmwareState;
use crate::protocol::{payload_kind, Client};
use crate::session::SessionState;
use crate::trace::TraceState;

/// The ROM bootloader's USB identity.
const DFU_VID: u16 = 0x0483;
const DFU_PID: u16 = 0xDF11;

/// How long the bootloader may take to leave USB once told to start the image.
const LEAVE_WAIT: Duration = Duration::from_secs(5);

#[derive(Clone, Copy)]
pub(crate) struct Timing {
    pub bootloader: Duration,
    pub confirm: Duration,
    pub poll: Duration,
}

const TIMING: Timing = Timing {
    bootloader: Duration::from_secs(10),
    confirm: Duration::from_secs(15),
    poll: Duration::from_millis(250),
};

/// One progress report: the step that started, or the bytes written so far.
#[derive(Clone, Debug, PartialEq, serde::Serialize)]
pub struct Progress {
    pub step: &'static str,
    pub written: usize,
    pub total: usize,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize)]
pub struct Outcome {
    /// `confirmed` or `written`.
    pub result: &'static str,
    /// The identity the device reports, or the image's when unconfirmed.
    pub build_id: String,
}

pub(crate) enum Bootloader {
    Open,
    NotFound,
    NotAccessible,
}

pub(crate) type Report = Arc<dyn Fn(Progress) + Send + Sync>;

/// What the update acts on: the serial session and the bootloader's USB device.
pub(crate) trait Board {
    /// With a session connected, ask for the bootloader and close the session
    /// on acceptance: its port, or the board's cause. `None` with no session.
    fn enter_bootloader(&mut self) -> Option<Result<String, String>>;
    fn open_bootloader(&mut self) -> Bootloader;
    /// Write the image and start it, calling `written` with each byte count.
    fn write(&mut self, image: &[u8], written: Box<dyn FnMut(usize) + Send>) -> Result<(), String>;
    /// Re-open the session on `port`: the identity the device reports.
    fn reopen_session(&mut self, port: &str) -> Result<String, String>;
}

/// The bootloader request over a session: accepted, or the board's cause.
pub(crate) fn request_entry(client: &Client) -> Result<(), String> {
    let request = Payload::EnterBootloaderRequest(pcs_proto::shared::EnterBootloaderRequest::default());
    match client.request(request)? {
        Payload::Response(r) if r.accepted => Ok(()),
        Payload::Response(r) => Err(r.cause),
        other => Err(format!("unexpected reply: {}", payload_kind(&other))),
    }
}

// [impl->app~conn_006~1] the applicable steps in order, the first failure's
// cause ending the update.
// [impl->app~conn_007~1] each step reported as it starts, and the bytes
// written through the Write step.
pub(crate) fn run(
    board: &mut dyn Board,
    image: &[u8],
    build_id: &str,
    selected_port: Option<String>,
    timing: Timing,
    report: Report,
) -> Result<Outcome, String> {
    let total = image.len();
    let step = |name: &'static str, written: usize| report(Progress { step: name, written, total });

    step("entry", 0);
    let port = match board.enter_bootloader() {
        Some(entered) => Some(entered?),
        None => selected_port,
    };

    step("bootloader", 0);
    let deadline = Instant::now() + timing.bootloader;
    loop {
        match board.open_bootloader() {
            Bootloader::Open => break,
            Bootloader::NotAccessible => return Err("bootloader not accessible".into()),
            Bootloader::NotFound if Instant::now() >= deadline => return Err("bootloader not found".into()),
            Bootloader::NotFound => std::thread::sleep(timing.poll),
        }
    }

    step("write", 0);
    let write_report = report.clone();
    board
        .write(
            image,
            Box::new(move |written| write_report(Progress { step: "write", written, total })),
        )
        .map_err(|e| format!("write failed: {e}"))?;

    let Some(port) = port else {
        return Ok(Outcome { result: "written", build_id: build_id.to_string() });
    };
    step("confirm", total);
    let deadline = Instant::now() + timing.confirm;
    loop {
        match board.reopen_session(&port) {
            Ok(reported) if reported == build_id => {
                return Ok(Outcome { result: "confirmed", build_id: reported });
            }
            Ok(_) => return Err("identity not confirmed".into()),
            Err(_) if Instant::now() >= deadline => return Err("identity not confirmed".into()),
            Err(_) => std::thread::sleep(timing.poll),
        }
    }
}

fn find_bootloader() -> Option<nusb::DeviceInfo> {
    use nusb::MaybeFuture;
    nusb::list_devices()
        .wait()
        .ok()?
        .find(|d| d.vendor_id() == DFU_VID && d.product_id() == DFU_PID)
}

/// The app's session and the USB bus.
struct AppBoard {
    app: AppHandle,
    device: Option<dfu_nusb::DfuNusb>,
}

impl Board for AppBoard {
    fn enter_bootloader(&mut self) -> Option<Result<String, String>> {
        let session = self.app.state::<SessionState>();
        let port = crate::session::live_port(&session)?;
        let (client, _, _) = crate::session::session_handles(&session).ok()?;
        Some(request_entry(&client).map(|()| {
            // The firmware enters with or without a host; closing here keeps
            // the port's loss from reading as a dropped link.
            crate::trace::drop_session_state(&self.app.state::<TraceState>());
            crate::session::teardown(&session);
            port
        }))
    }

    fn open_bootloader(&mut self) -> Bootloader {
        use nusb::MaybeFuture;
        let Some(info) = find_bootloader() else {
            return Bootloader::NotFound;
        };
        let opened = info.open().wait().map_err(dfu_nusb::Error::from).and_then(|device| {
            let interface = device.claim_interface(0).wait()?;
            pollster::block_on(dfu_nusb::DfuNusb::open(device, interface, 0))
        });
        match opened {
            Ok(device) => {
                self.device = Some(device);
                Bootloader::Open
            }
            // Windows: no WinUSB driver bound to the device.
            Err(_) => Bootloader::NotAccessible,
        }
    }

    fn write(&mut self, image: &[u8], mut written: Box<dyn FnMut(usize) + Send>) -> Result<(), String> {
        let device = self.device.take().ok_or("bootloader not open")?;
        let done = Arc::new(AtomicUsize::new(0));
        let counter = done.clone();
        let mut dfu = device.into_sync_dfu();
        dfu.with_progress(move |bytes| {
            written(counter.fetch_add(bytes, Ordering::Relaxed) + bytes);
        });
        // The start command is the last transfer, and the device leaves USB
        // under it: an error there, with every byte written, is that leaving.
        if let Err(e) = dfu.download_from_slice(image) {
            if done.load(Ordering::Relaxed) < image.len() {
                return Err(e.to_string());
            }
        }
        let deadline = Instant::now() + LEAVE_WAIT;
        while find_bootloader().is_some() {
            if Instant::now() >= deadline {
                return Err("the bootloader did not start the image".into());
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        Ok(())
    }

    fn reopen_session(&mut self, port: &str) -> Result<String, String> {
        crate::session::connect_blocking(
            &self.app,
            &self.app.state::<SessionState>(),
            &self.app.state::<TraceState>(),
            port.to_string(),
        )
    }
}

/// One update at a time.
#[derive(Default)]
pub struct UpdateState(AtomicBool);

/// True while a bootloader device is on USB.
// [impl->app~views_029~1]
#[tauri::command]
pub async fn bootloader_present() -> bool {
    tauri::async_runtime::spawn_blocking(|| find_bootloader().is_some())
        .await
        .unwrap_or(false)
}

/// Write the loaded ELF's image to the device; `port` is the selected serial
/// port when no session is connected.
// [impl->app~conn_006~1]
#[tauri::command]
pub async fn update_firmware(app: AppHandle, port: Option<String>) -> Result<Outcome, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let (image, build_id) = {
            let firmware = app.state::<FirmwareState>();
            let guard = firmware.0.lock().map_err(|_| "firmware state poisoned")?;
            let loaded = guard.as_ref().ok_or("no firmware ELF loaded")?;
            (loaded.image.clone().ok_or("the loaded ELF holds no firmware image")?, loaded.build_id.clone())
        };
        let running = app.state::<UpdateState>();
        if running.0.swap(true, Ordering::SeqCst) {
            return Err("an update is running".to_string());
        }
        let emit_app = app.clone();
        let report: Report = Arc::new(move |progress| {
            let _ = emit_app.emit("firmware-update", progress);
        });
        let mut board = AppBoard { app: app.clone(), device: None };
        let outcome = run(&mut board, &image, &build_id, port, TIMING, report);
        running.0.store(false, Ordering::SeqCst);
        outcome
    })
    .await
    .map_err(|e| format!("update firmware: {e}"))?
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::{wait_for_requests, SharedBuf};
    use prost::Message;
    use std::sync::Mutex;

    const FAST: Timing = Timing {
        bootloader: Duration::from_millis(30),
        confirm: Duration::from_millis(30),
        poll: Duration::from_millis(2),
    };

    const IMAGE: [u8; 2500] = [0xA5; 2500];
    const BUILD: &str = "0123456789ab";

    /// A scripted board that records what the update did to it.
    #[derive(Default)]
    struct FakeBoard {
        /// The session's answer to the entry request; `None` is no session.
        entry: Option<Result<String, String>>,
        /// Polls that find no bootloader before one opens; `None` is never.
        bootloader_after: Option<u32>,
        accessible: bool,
        write_error: Option<String>,
        /// Reopen attempts that fail before the session returns `reported`.
        session_after: u32,
        reported: Option<String>,
        calls: Vec<String>,
    }

    impl FakeBoard {
        /// A connected board that takes the update and comes back with `BUILD`.
        fn healthy() -> Self {
            Self {
                entry: Some(Ok("COM8".into())),
                bootloader_after: Some(2),
                accessible: true,
                session_after: 2,
                reported: Some(BUILD.into()),
                ..Self::default()
            }
        }
    }

    impl Board for FakeBoard {
        fn enter_bootloader(&mut self) -> Option<Result<String, String>> {
            self.calls.push("entry".into());
            self.entry.clone()
        }
        fn open_bootloader(&mut self) -> Bootloader {
            self.calls.push("open".into());
            match self.bootloader_after {
                Some(0) if self.accessible => Bootloader::Open,
                Some(0) => Bootloader::NotAccessible,
                Some(left) => {
                    self.bootloader_after = Some(left - 1);
                    Bootloader::NotFound
                }
                None => Bootloader::NotFound,
            }
        }
        fn write(&mut self, image: &[u8], mut written: Box<dyn FnMut(usize) + Send>) -> Result<(), String> {
            self.calls.push(format!("write {}", image.len()));
            let mut done = 0;
            for block in image.chunks(1024) {
                if let Some(error) = self.write_error.take() {
                    return Err(error);
                }
                done += block.len();
                written(done);
            }
            Ok(())
        }
        fn reopen_session(&mut self, port: &str) -> Result<String, String> {
            self.calls.push(format!("reopen {port}"));
            if self.session_after > 0 {
                self.session_after -= 1;
                return Err("port absent".into());
            }
            self.reported.clone().ok_or_else(|| "port absent".to_string())
        }
    }

    fn update(board: &mut FakeBoard, port: Option<&str>) -> (Result<Outcome, String>, Vec<Progress>) {
        let seen: Arc<Mutex<Vec<Progress>>> = Arc::default();
        let sink = seen.clone();
        let report: Report = Arc::new(move |p| sink.lock().unwrap().push(p));
        let outcome = run(board, &IMAGE, BUILD, port.map(String::from), FAST, report);
        let progress = seen.lock().unwrap().clone();
        (outcome, progress)
    }

    fn steps(progress: &[Progress]) -> Vec<&'static str> {
        let mut steps: Vec<&'static str> = progress.iter().map(|p| p.step).collect();
        steps.dedup();
        steps
    }

    // [test->app~conn_006~1]
    // [test->app~conn_007~1] the four steps in order, the byte count at the
    // image's size before Confirm is reported.
    #[test]
    fn a_connected_board_is_entered_written_and_confirmed() {
        let mut board = FakeBoard::healthy();
        let (outcome, progress) = update(&mut board, None);
        assert_eq!(outcome, Ok(Outcome { result: "confirmed", build_id: BUILD.into() }));
        assert_eq!(steps(&progress), ["entry", "bootloader", "write", "confirm"]);

        let writes: Vec<usize> = progress.iter().filter(|p| p.step == "write").map(|p| p.written).collect();
        assert_eq!(writes, [0, 1024, 2048, 2500]);
        let confirm = progress.iter().position(|p| p.step == "confirm").unwrap();
        assert_eq!(progress[confirm - 1].written, IMAGE.len());
        assert!(progress.iter().all(|p| p.total == IMAGE.len()));
        assert_eq!(board.calls.last().map(String::as_str), Some("reopen COM8"));
    }

    // [test->app~conn_006~1]
    #[test]
    fn a_rejected_entry_resolves_with_the_boards_cause_and_opens_no_device() {
        let mut board = FakeBoard { entry: Some(Err("bridge enabled".into())), ..FakeBoard::healthy() };
        let (outcome, _) = update(&mut board, None);
        assert_eq!(outcome, Err("bridge enabled".into()));
        assert_eq!(board.calls, ["entry"]);
    }

    // [test->app~conn_006~1] a board already in its bootloader is written
    // with no entry request, and confirmed on the selected port.
    #[test]
    fn a_board_in_its_bootloader_is_written_without_an_entry_request() {
        let mut board = FakeBoard { entry: None, bootloader_after: Some(0), ..FakeBoard::healthy() };
        let (outcome, _) = update(&mut board, Some("COM3"));
        assert_eq!(outcome, Ok(Outcome { result: "confirmed", build_id: BUILD.into() }));
        assert_eq!(board.calls[..3], ["entry", "open", "write 2500"]);
        assert!(board.calls[3..].iter().all(|c| c == "reopen COM3"));
    }

    // [test->app~conn_006~1]
    #[test]
    fn with_no_port_selected_the_update_resolves_written() {
        let mut board = FakeBoard { entry: None, bootloader_after: Some(0), ..FakeBoard::healthy() };
        let (outcome, progress) = update(&mut board, None);
        assert_eq!(outcome, Ok(Outcome { result: "written", build_id: BUILD.into() }));
        assert_eq!(steps(&progress), ["entry", "bootloader", "write"]);
        assert_eq!(board.calls, ["entry", "open", "write 2500"]);
    }

    // [test->app~conn_006~1] each failure cause of the table.
    #[test]
    fn each_failing_step_resolves_with_its_cause() {
        let mut absent = FakeBoard { bootloader_after: None, ..FakeBoard::healthy() };
        assert_eq!(update(&mut absent, None).0, Err("bootloader not found".into()));
        assert!(!absent.calls.iter().any(|c| c.starts_with("write")));

        let mut locked = FakeBoard { accessible: false, ..FakeBoard::healthy() };
        assert_eq!(update(&mut locked, None).0, Err("bootloader not accessible".into()));

        let mut failing = FakeBoard { write_error: Some("stall".into()), ..FakeBoard::healthy() };
        assert_eq!(update(&mut failing, None).0, Err("write failed: stall".into()));
        assert!(!failing.calls.iter().any(|c| c.starts_with("reopen")));

        let mut other = FakeBoard { reported: Some("ffffffffffff".into()), ..FakeBoard::healthy() };
        assert_eq!(update(&mut other, None).0, Err("identity not confirmed".into()));

        let mut silent = FakeBoard { reported: None, ..FakeBoard::healthy() };
        assert_eq!(update(&mut silent, None).0, Err("identity not confirmed".into()));
    }

    fn reply(request_id: u32, accepted: bool, cause: &str) -> Vec<u8> {
        let env = pcs_proto::shared::Envelope {
            request_id,
            payload: Some(Payload::Response(pcs_proto::shared::Response { accepted, cause: cause.into() })),
        };
        pcs_wire::frame(&env.encode_to_vec())
    }

    // [test->app~conn_006~1] the Entry step's request and its two verdicts.
    #[test]
    fn the_entry_request_is_an_enter_bootloader_request() {
        for (accepted, cause, expected) in [(true, "", Ok(())), (false, "bridge enabled", Err("bridge enabled".to_string()))] {
            let buf = SharedBuf::default();
            let client = Arc::new(Client::new(Box::new(buf.clone())));
            let mut pump = client.pump(Box::new(|_| {}));
            let worker = {
                let c = client.clone();
                std::thread::spawn(move || request_entry(&c))
            };
            let ids = wait_for_requests(&buf, 1);
            let wire = buf.0.lock().unwrap().clone();
            let sent = pcs_proto::shared::Envelope::decode(pcs_wire::parse_frames(&wire)[0].as_slice()).unwrap();
            assert!(matches!(sent.payload, Some(Payload::EnterBootloaderRequest(_))));

            pump.push(&reply(ids[0], accepted, cause));
            assert_eq!(worker.join().unwrap(), expected);
        }
    }
}
