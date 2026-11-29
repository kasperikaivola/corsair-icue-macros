"""Step 0: verify the SDK can do what the daemon relies on.

Run with iCUE open and "Enable SDK" switched on in iCUE settings:

    .venv\\Scripts\\python spike_test.py

It checks, in order:
  1. a session connects and the K95 is listed
  2. which G-key LEDs the SDK exposes
  3. coloring ONLY G10 leaves every other key on the iCUE profile (shared mode)
  4. alpha=0 hands G10 back to the iCUE profile
  5. whether G-key presses arrive as SDK key events (optional feature)
"""

import threading
import time

from cuesdk import (
    CorsairAccessLevel,
    CorsairDeviceFilter,
    CorsairDeviceType,
    CorsairEventId,
    CorsairKeyEventConfiguration,
    CorsairLedColor,
    CorsairLedGroup,
    CorsairSessionState,
    CueSdk,
)

TEST_KEY = 10
connected = threading.Event()


def luid(n):
    return (CorsairLedGroup.CLG_KeyboardGKeys << 16) | n


def on_state(evt):
    print(f"  session -> {evt.state}")
    if evt.state == CorsairSessionState.CSS_Connected:
        connected.set()


def step(title):
    print(f"\n== {title}")


sdk = CueSdk()
step("1. connect")
print("  connect():", sdk.connect(on_state))
if not connected.wait(10):
    raise SystemExit("  Not connected after 10 s. Is iCUE running with the SDK enabled?")

devices, err = sdk.get_devices(CorsairDeviceFilter(device_type_mask=CorsairDeviceType.CDT_Keyboard))
for d in devices or []:
    print(f"  keyboard: {d.model!r} id={d.device_id} leds={d.led_count}")
if not devices:
    raise SystemExit(f"  No keyboards ({err})")
dev = next((d for d in devices if "k95" in d.model.lower()), devices[0])

step("2. G-key LEDs")
positions, _ = sdk.get_led_positions(dev.device_id)
groups = {}
for p in positions:
    groups.setdefault(p.id >> 16, []).append(p.id & 0xFFFF)
for g, idx in sorted(groups.items()):
    print(f"  group {g}: {len(idx)} leds (index {min(idx)}..{max(idx)})")
gkeys = sorted(i for i in groups.get(CorsairLedGroup.CLG_KeyboardGKeys, []))
print("  G-keys exposed:", ", ".join(f"G{i}" for i in gkeys) or "NONE")

print("  request_control(shared):", sdk.request_control(dev.device_id, CorsairAccessLevel.CAL_Shared))

step(f"3. G{TEST_KEY} solid magenta for 5 s - all OTHER keys should keep your iCUE lighting")
for _ in range(50):
    sdk.set_led_colors(dev.device_id, [CorsairLedColor(id=luid(TEST_KEY), r=255, g=0, b=255, a=255)])
    time.sleep(0.1)

step(f"4. G{TEST_KEY} alpha=0 for 5 s - it should return to the iCUE profile color")
for _ in range(50):
    sdk.set_led_colors(dev.device_id, [CorsairLedColor(id=luid(TEST_KEY), r=255, g=0, b=255, a=0)])
    time.sleep(0.1)

step("5. press some G-keys within 15 s (events are NOT intercepted, iCUE still runs its actions)")


def on_event(evt):
    if evt.id == CorsairEventId.CEI_KeyEvent:
        k = evt.data
        print(f"  key event: G{int(k.key_id.value)} {'down' if k.is_pressed else 'up'}")


print("  subscribe:", sdk.subscribe_for_events(on_event))
for n in range(1, 19):
    sdk.configure_key_event(dev.device_id, CorsairKeyEventConfiguration(key_id=n, is_intercepted=False))
time.sleep(15)

# Keep the ctypes callbacks alive across these calls (cuesdk drops them first -> crash).
_keep = (sdk.event_handler, sdk.session_state_changed_event_handler)
sdk.unsubscribe_from_events()
sdk.disconnect()
print("\nDone. Write down what you saw for steps 3-5 (see AGENTS.md > Open questions).")
