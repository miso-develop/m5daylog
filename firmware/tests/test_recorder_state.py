"""Task #48 host contract tests: explicit lifecycle, fail-loud, low battery.

Stdlib only: no ESP-IDF, device, network, or external packages. These tests
lock the portable lifecycle model plus the source-level wiring needed to keep
SD/mic/DMA failures from being mistaken for RECORDING. Physical LED/battery
behavior remains in the consolidated Device milestone gate after #50.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
COMP = REPO / "firmware/components/recorder"
MAIN = REPO / "firmware/main/main.c"
CFG = COMP / "include/recorder_config.h"
STATE_H = COMP / "include/recorder_state.h"
STATE_C = COMP / "recorder_state.c"
POWER_C = COMP / "recorder_power.c"
LED_C = COMP / "recorder_status_led.c"
CMAKE = COMP / "CMakeLists.txt"

STATES = (
    "BOOT",
    "RECOVER",
    "RECORDING",
    "USB_PREPARE",
    "USB_SYNC",
    "REMOUNT",
    "LOW_BATTERY_STOP",
    "ERROR",
)


def mirror_transition(state, next_state):
    if state == next_state:
        return next_state
    if next_state == "ERROR" and state != "ERROR":
        return "ERROR"
    if state in ("LOW_BATTERY_STOP", "ERROR"):
        return None
    allowed = {
        "BOOT": {"RECOVER"},
        "RECOVER": {"RECORDING"},
        "RECORDING": {"USB_PREPARE", "LOW_BATTERY_STOP"},
        "USB_PREPARE": {"USB_SYNC"},
        "USB_SYNC": {"REMOUNT"},
        "REMOUNT": {"RECOVER"},
    }
    return next_state if next_state in allowed.get(state, set()) else None


def test_state_set_matches_spec_36():
    hdr = STATE_H.read_text(encoding="utf-8")
    src = STATE_C.read_text(encoding="utf-8")
    for state in STATES:
        assert f"RECORDER_STATE_{state}" in hdr
        assert f'"{state}"' in src


def test_state_transition_contract():
    assert mirror_transition("BOOT", "RECOVER") == "RECOVER"
    assert mirror_transition("RECOVER", "RECORDING") == "RECORDING"
    assert mirror_transition("RECORDING", "LOW_BATTERY_STOP") == "LOW_BATTERY_STOP"
    assert mirror_transition("RECORDING", "USB_PREPARE") == "USB_PREPARE"
    assert mirror_transition("USB_PREPARE", "USB_SYNC") == "USB_SYNC"
    assert mirror_transition("USB_SYNC", "REMOUNT") == "REMOUNT"
    assert mirror_transition("REMOUNT", "RECOVER") == "RECOVER"
    # Fatal failure can supersede any non-ERROR state, including a failed
    # low-battery finalize after the safe-stop decision was already made.
    assert mirror_transition("LOW_BATTERY_STOP", "ERROR") == "ERROR"
    assert mirror_transition("ERROR", "RECORDING") is None
    assert mirror_transition("BOOT", "RECORDING") is None


def test_state_event_is_jsonl_and_cause_traceable():
    src = STATE_C.read_text(encoding="utf-8")
    for key in (
        '"event"', '"timestamp"', '"from"', '"to"', '"reason"',
        '"batteryMv"',
    ):
        assert key.replace('"', '\\"') in src or key in src
    for reason in (
        "sd-mount",
        "sd-write",
        "sd-flush",
        "mic-init",
        "i2s-read",
        "dma-overrun",
        "buffer-overflow",
        "low-battery",
        "manifest",
        "finalize",
    ):
        assert f'"{reason}"' in src
    assert 'fopen(path, "ab")' in src
    assert "fflush(f)" in src
    assert '"}\\n"' in src or "}\\n" in src


def test_capsule_power_hold_and_battery_monitor_use_verified_board_mapping():
    cfg = CFG.read_text(encoding="utf-8")
    src = POWER_C.read_text(encoding="utf-8")
    main = MAIN.read_text(encoding="utf-8")
    assert "#define RECORDER_POWER_HOLD_PIN 46" in cfg
    assert "recorder_power_enable_hold" in src
    assert "gpio_set_level((gpio_num_t)RECORDER_POWER_HOLD_PIN, 1)" in src
    # HOLD must be asserted from app_main before recorder tasks are started.
    assert main.index("recorder_power_enable_hold()") < main.index(
        'xTaskCreate(recorder_writer_task, "rec_writer"'
    )
    assert "#define RECORDER_BATTERY_ADC_PIN 6" in cfg
    assert "ADC_UNIT_1" in src
    assert "ADC_CHANNEL_5" in src
    assert "RECORDER_BATTERY_DIVIDER_NUM 2" in src
    assert "adc_cali_raw_to_voltage" in src
    assert "#define RECORDER_LOW_BATTERY_MV 3600" in cfg
    assert "RECORDER_LOW_BATTERY_CONFIRM_SAMPLES 3u" in cfg


def test_battery_samples_feed_start_and_stop_events():
    main = MAIN.read_text(encoding="utf-8")
    capture = main.split("static void recorder_capture_task", 1)[1]
    assert capture.index("recorder_power_read_battery_mv(&start_mv)") < capture.index(
        "pdm_capture_init(&cfg"
    )
    assert "RECORDER_REASON_NONE, start_mv)" in capture
    monitor = main.split("static void recorder_battery_task", 1)[1].split(
        "static void recorder_capture_task", 1
    )[0]
    update = monitor.index("s_last_battery_mv = battery_mv")
    assert monitor.index("xSemaphoreTake(s_state_lock") < update
    assert update < monitor.index("xSemaphoreGive(s_state_lock)")
    assert "RECORDER_REASON_LOW_BATTERY," in monitor


def test_rotation_battery_is_queued_after_manifest_and_written_outside_rotation():
    main = MAIN.read_text(encoding="utf-8")
    writer = main.split("static void recorder_writer_task", 1)[1]
    capture = writer.index("rotation_mv = s_last_battery_mv")
    commit = writer.index("recorder_manifest_record_wav(", capture)
    queue = writer.index("pending_mv = rotation_mv", commit)
    assert capture < writer.index("wav_rotation_finalize_once(", capture) < commit < queue
    assert "append_rotation_battery(" not in writer[capture:writer.index("rotation_hash_begin()", queue)]
    assert writer.count("append_rotation_battery(rotations, pending_mv)") == 2


def test_status_led_is_dark_normally_and_distinguishes_terminal_states():
    cfg = CFG.read_text(encoding="utf-8")
    src = LED_C.read_text(encoding="utf-8")
    assert "#define RECORDER_STATUS_LED_DATA_PIN 21" in cfg
    assert "#define RECORDER_STATUS_LED_POWER_PIN 38" in cfg
    assert "RECORDER_STATE_ERROR" in src
    assert "RECORDER_STATE_LOW_BATTERY_STOP" in src
    assert "recorder_status_led_write(0, 24, 0, true)" in src
    assert "recorder_status_led_write(0, 0, 24, true)" in src
    confirm = src.split("void recorder_status_led_confirm", 1)[1]
    before, after = confirm.split("vTaskDelay(pdMS_TO_TICKS(2000))")
    assert "s_led_state == expected" in before and "s_led_state == expected" in after
    assert "xSemaphoreGive(s_led_lock)" in before
    runtime = (MAIN.parent / "task49_runtime.c").read_text(encoding="utf-8")
    pulse = runtime.index("recorder_status_led_confirm(RECORDER_STATE_USB_SYNC)")
    assert runtime.index("usb_msc_ownership_complete_release_quiesce()") < pulse
    assert pulse < runtime.index("recorder_power_shutdown()")
    assert "recorder_status_led_write(32, 0, 0, true)" in src
    assert "recorder_status_led_write(24, 8, 0, true)" in src
    assert "recorder_status_led_write(0, 0, 0, false)" in src
    # Terminal indication is monotonic: delayed work cannot hide ERROR or
    # turn a completed LOW_BATTERY_STOP back to the normal-dark state.
    assert "s_led_state == RECORDER_STATE_ERROR" in src
    assert "s_led_state == RECORDER_STATE_LOW_BATTERY_STOP" in src


def test_terminal_blink_count_and_precedence():
    src = LED_C.read_text(encoding="utf-8")
    blink = src.split("void recorder_status_led_blink_stop", 1)[1].split(
        "void recorder_status_led_deinit", 1
    )[0]
    assert "state == RECORDER_STATE_ERROR ? 2 : 1" in blink
    assert "state != RECORDER_STATE_LOW_BATTERY_STOP" in blink
    assert blink.index("s_led_state == state") < blink.index("recorder_status_led_write")
    locked = blink.split("xSemaphoreTake", 1)[1].split("xSemaphoreGive", 1)[0]
    assert "vTaskDelay" not in locked
    assert "recorder_status_led_blink_stop(state)" in MAIN.read_text(encoding="utf-8")


def test_status_led_serializes_shared_rmt_access_across_recorder_tasks():
    src = LED_C.read_text(encoding="utf-8")
    assert '#include "freertos/semphr.h"' in src
    assert "static SemaphoreHandle_t s_led_lock" in src

    set_at = src.index("esp_err_t recorder_status_led_set_state")
    deinit_at = src.index("void recorder_status_led_deinit", set_at)
    set_src = src[set_at:deinit_at]

    take = "xSemaphoreTake(s_led_lock, portMAX_DELAY)"
    give = "xSemaphoreGive(s_led_lock)"
    assert take in set_src
    assert give in set_src
    # The terminal-precedence guards and RMT write must all execute only
    # after acquiring the same component-local mutex.
    assert set_src.index(take) < set_src.index(
        "s_led_state == RECORDER_STATE_ERROR"
    )
    assert set_src.index(take) < set_src.index(
        "s_led_state == RECORDER_STATE_LOW_BATTERY_STOP"
    )
    assert set_src.index(take) < set_src.index("recorder_status_led_write")
    assert set_src.rindex(give) > set_src.index("recorder_status_led_write")


def test_task_48_sources_are_in_component_build():
    cmake = CMAKE.read_text(encoding="utf-8")
    for source in (
        '"recorder_state.c"',
        '"recorder_power.c"',
        '"recorder_status_led.c"',
    ):
        assert source in cmake
    assert "esp_adc" in cmake
    assert "esp_driver_rmt" in cmake


def test_main_wires_state_failures_and_low_battery_monitor():
    main = MAIN.read_text(encoding="utf-8")
    for symbol in (
        "recorder_state_machine_init",
        "recorder_transition_state",
        "recorder_enter_error",
        "recorder_battery_task",
        "recorder_power_read_battery_mv",
        "RECORDER_LOW_BATTERY_CONFIRM_SAMPLES",
        "RECORDER_STATE_RECOVER",
        "RECORDER_STATE_RECORDING",
        "RECORDER_STATE_LOW_BATTERY_STOP",
        "RECORDER_STATE_ERROR",
    ):
        assert symbol in main, symbol
    # Each loss/failure class from #48 must map to an explicit ERROR reason.
    for reason in (
        "RECORDER_REASON_SD_MOUNT",
        "RECORDER_REASON_SD_WRITE",
        "RECORDER_REASON_SD_FLUSH",
        "RECORDER_REASON_MIC_INIT",
        "RECORDER_REASON_I2S_READ",
        "RECORDER_REASON_DMA_OVERRUN",
        "RECORDER_REASON_BUFFER_OVERFLOW",
    ):
        assert reason in main, reason
    # Final status must not collapse every stop into ERROR/stopped.
    assert "LOW_BATTERY_STOP" in main
    assert "reason: stopped" not in main


def test_low_battery_policy_is_voltage_based_not_fake_soc_percentage():
    cfg = CFG.read_text(encoding="utf-8").lower()
    main = MAIN.read_text(encoding="utf-8").lower()
    assert "recalibr" in cfg
    assert "battery_mv" in main or "battery mv" in main
    assert "battery_percent" not in main


def test_recording_is_published_only_after_mic_init_succeeds():
    main = MAIN.read_text(encoding="utf-8")
    capture_at = main.index("static void recorder_capture_task")
    writer_at = main.index("static void recorder_writer_task", capture_at)
    app_main_at = main.index("void app_main", writer_at)
    capture = main[capture_at:writer_at]
    writer = main[writer_at:app_main_at]

    # Writer readiness proves storage/sink readiness only. Publishing the
    # RECORDING lifecycle belongs after successful mic initialization.
    assert "recorder_transition_state(RECORDER_STATE_RECORDING" not in writer
    init_at = capture.find("pdm_capture_init(&cfg, &capture)")
    mic_error_at = capture.find("recorder_enter_error(RECORDER_REASON_MIC_INIT)")
    recording_at = capture.find(
        "recorder_transition_state(RECORDER_STATE_RECORDING"
    )
    assert init_at >= 0
    assert mic_error_at > init_at
    assert recording_at > mic_error_at
