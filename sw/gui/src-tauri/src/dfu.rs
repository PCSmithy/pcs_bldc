//! The STM32 ROM bootloader as a USB DFU device. Self-contained: no `crate::`
//! references, so the bench writer (`examples/dfu_write.rs`) compiles it
//! standalone.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use nusb::MaybeFuture;

/// The ROM bootloader's USB identity.
const VID: u16 = 0x0483;
const PID: u16 = 0xDF11;

/// How long the bootloader may take to leave USB once told to start the image.
const LEAVE_WAIT: Duration = Duration::from_secs(5);

pub enum Open {
    Device(dfu_nusb::DfuNusb),
    NotFound,
    /// Present but not openable. Windows: no WinUSB driver bound to it.
    NotAccessible,
}

fn find() -> Option<nusb::DeviceInfo> {
    nusb::list_devices()
        .wait()
        .ok()?
        .find(|d| d.vendor_id() == VID && d.product_id() == PID)
}

/// True while a bootloader device is on USB.
pub fn present() -> bool {
    find().is_some()
}

pub fn open() -> Open {
    let Some(info) = find() else {
        return Open::NotFound;
    };
    let opened = info.open().wait().map_err(dfu_nusb::Error::from).and_then(|device| {
        let interface = device.claim_interface(0).wait()?;
        pollster::block_on(dfu_nusb::DfuNusb::open(device, interface, 0))
    });
    match opened {
        Ok(device) => Open::Device(device),
        Err(_) => Open::NotAccessible,
    }
}

/// Write the image and start it, calling `written` with each byte count;
/// returns once the device has left USB.
pub fn write(
    device: dfu_nusb::DfuNusb,
    image: &[u8],
    mut written: Box<dyn FnMut(usize) + Send>,
) -> Result<(), String> {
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
    while present() {
        if Instant::now() >= deadline {
            return Err("the bootloader did not start the image".into());
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    Ok(())
}
