//! Bench writer for `tools/bench/firmware_update.py`: the app's own image
//! extraction and DFU write, with no app around them.
//!
//!   dfu_write identity <elf>   print the ELF's build identity and image size
//!   dfu_write write <elf>      wait for the bootloader, write the image

#[allow(dead_code)]
#[path = "../src/dfu.rs"]
mod dfu;
#[allow(dead_code)]
#[path = "../src/firmware.rs"]
mod firmware;

use std::path::Path;
use std::time::{Duration, Instant};

const BOOTLOADER_WAIT: Duration = Duration::from_secs(10);

fn run(mode: &str, elf: &str) -> Result<(), String> {
    let loaded = firmware::LoadedFirmware::load(Path::new(elf))?;
    let image = loaded.image.ok_or("the ELF holds no firmware image")?;
    println!("identity {}", loaded.build_id);
    println!("image {}", image.len());
    if mode == "identity" {
        return Ok(());
    }

    let started = Instant::now();
    let device = loop {
        match dfu::open() {
            dfu::Open::Device(device) => break device,
            dfu::Open::NotAccessible => return Err("bootloader not accessible".into()),
            dfu::Open::NotFound if started.elapsed() >= BOOTLOADER_WAIT => {
                return Err("bootloader not found".into())
            }
            dfu::Open::NotFound => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    println!("bootloader {}", started.elapsed().as_millis());

    let total = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let seen = total.clone();
    dfu::write(
        device,
        &image,
        Box::new(move |written| seen.store(written, std::sync::atomic::Ordering::Relaxed)),
    )?;
    println!("written {}", total.load(std::sync::atomic::Ordering::Relaxed));
    Ok(())
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let ok = matches!(args.get(1).map(String::as_str), Some("identity" | "write")) && args.len() == 3;
    if !ok {
        eprintln!("usage: dfu_write identity|write <elf>");
        std::process::exit(2);
    }
    if let Err(e) = run(&args[1], &args[2]) {
        eprintln!("error: {e}");
        std::process::exit(1);
    }
}
