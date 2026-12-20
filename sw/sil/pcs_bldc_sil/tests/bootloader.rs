//! Bootloader entry on request (fw~conn_server_009, fw~hal_bootloader_001) on the
//! board world: an accepted EnterBootloaderRequest asks the driver for entry
//! 100 ms after its reply, host connected or gone; the bridge enabled refuses the
//! request, and enabled at the entry's moment drops it.
//!
//! The sim driver holds the marker and counts the resets it is asked for; the
//! start of the ROM bootloader itself is a bench check.

mod common;

use common::proto::{command, enter_bootloader, speed_setpoint};
use common::{accepted, bool_at, cause, exchange, tap_button, u64_at, MC, MODE_FOC_VELOCITY, MODE_OFF};
use pcs_bldc_sil::board::{align_dwell_ms, board_with, GATE_BRINGUP_MS};
use pcs_bldc_sil::{cid, Sil};

/// The server's delay from the reply to the entry, and the bound on its lateness.
const ENTRY_DELAY_MS: u64 = 100;
const ENTRY_LATEST_MS: u64 = 105;

fn resets(sim: &Sil) -> u64 {
    u64_at(sim, "HW_bootloader_data.resetCount")
}

fn marker_set(sim: &Sil) -> bool {
    bool_at(sim, "HW_bootloader_data.markerSet")
}

fn bridge_enabled(sim: &Sil) -> bool {
    bool_at(sim, &format!("{MC}.bridgeEnabled"))
}

/// The board world on the 50 us grid with the host connected and the gate up.
fn connected_board() -> Sil {
    let mut sim = board_with(Sil::options().grid_us(common::GRID_US), 0.0).sim;
    sim.write(&cid("HW_USB_sim_data.connected"), true).expect("connect the host");
    sim.run_for_ms(GATE_BRINGUP_MS);
    sim
}

/// Milliseconds from now to the first reset asked for, a millisecond at a time.
fn ms_to_entry(sim: &mut Sil) -> u64 {
    for ms in 1..=(2 * ENTRY_LATEST_MS) {
        sim.run_for_ms(1);
        if resets(sim) > 0 {
            return ms;
        }
    }
    panic!("no bootloader entry within {} ms", 2 * ENTRY_LATEST_MS);
}

/// An accepted request is followed by one entry inside the window, the host
/// staying or leaving once it has the reply.
fn entry_follows_the_reply(host_stays: bool) {
    let mut sim = connected_board();
    assert!(!marker_set(&sim), "no marker before the request");

    let (reply, _) = exchange(&mut sim, 1, enter_bootloader());
    assert!(accepted(&reply), "the request is accepted with the bridge disabled");
    assert_eq!(resets(&sim), 0, "the reply leaves before the entry");
    if !host_stays {
        sim.write(&cid("HW_USB_sim_data.connected"), false).expect("the host leaves");
    }

    // The reply left within the millisecond that ended the exchange.
    let after_ms = ms_to_entry(&mut sim);
    println!("bootloader: entry {after_ms} ms after the reply was seen (host stays: {host_stays})");
    assert!(
        (after_ms + 1 >= ENTRY_DELAY_MS) && (after_ms <= ENTRY_LATEST_MS),
        "entry {ENTRY_DELAY_MS} to {ENTRY_LATEST_MS} ms after the reply, got {after_ms} ms"
    );
    assert!(marker_set(&sim), "the entry request sets the marker");

    sim.run_for_ms(3 * ENTRY_DELAY_MS);
    assert_eq!(resets(&sim), 1, "one reset for one request");
}

// [test->fw~conn_server_009~1]
// [test->fw~hal_bootloader_001~1]
#[test]
fn an_accepted_request_enters_the_bootloader_after_its_reply() {
    entry_follows_the_reply(true);
}

// [test->fw~conn_server_009~1]
#[test]
fn the_entry_comes_with_the_host_gone() {
    entry_follows_the_reply(false);
}

// [test->fw~conn_server_009~1]
#[test]
fn the_request_is_refused_while_the_bridge_is_enabled() {
    let mut sim = connected_board();
    tap_button(&mut sim);
    sim.run_for_ms(align_dwell_ms(&sim) + 100);
    assert!(bridge_enabled(&sim), "the controls run the default method");

    let (reply, _) = exchange(&mut sim, 1, enter_bootloader());
    assert!(!accepted(&reply), "refused with the bridge enabled");
    assert_eq!(cause(&reply), "bridge enabled");

    sim.run_for_ms(3 * ENTRY_DELAY_MS);
    assert_eq!(resets(&sim), 0, "a refused request asks for no entry");
    assert!(!marker_set(&sim), "and leaves the marker clear");
    assert!(bridge_enabled(&sim), "the drive runs on");
}

// [test->fw~conn_server_009~1]
#[test]
fn a_bridge_enabled_at_the_entrys_moment_drops_it() {
    let mut sim = connected_board();
    let (reply, _) = exchange(&mut sim, 1, enter_bootloader());
    assert!(accepted(&reply), "accepted with the bridge disabled");

    // The host starts the drive inside the delay.
    let (reply, _) = exchange(&mut sim, 2, command(MODE_FOC_VELOCITY, vec![speed_setpoint(0, 2.0, 0.0)]));
    assert!(accepted(&reply), "the host starts the velocity method");
    sim.run_for_ms(3 * ENTRY_DELAY_MS);
    assert!(bridge_enabled(&sim), "the drive started inside the delay");
    assert_eq!(resets(&sim), 0, "the entry is dropped");
    assert!(!marker_set(&sim), "and the marker stays clear");

    // The dropped entry frees the service: off again, a new request goes through.
    let (reply, _) = exchange(&mut sim, 3, command(MODE_OFF, vec![]));
    assert!(accepted(&reply), "the host stops the drive");
    sim.run_for_ms(20);
    assert!(!bridge_enabled(&sim), "the drive is off");
    let (reply, _) = exchange(&mut sim, 4, enter_bootloader());
    assert!(accepted(&reply), "a later request is accepted");
    let after_ms = ms_to_entry(&mut sim);
    assert!(after_ms <= ENTRY_LATEST_MS, "and its entry comes, got {after_ms} ms");
}
