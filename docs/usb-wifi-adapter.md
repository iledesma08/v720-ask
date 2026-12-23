# USB Wi-Fi adapter for the camera link

For a Raspberry Pi whose built-in Wi-Fi hears the camera badly and neither can
move. Signs: `iw dev wlan0 link` shows about -65 dBm or worse, and live video
freezes for seconds and then comes back.

**It may not cure the freezes.** It improves what the Pi hears. The camera
keeps its own small antenna and its slow recovery after lost packets. Buy one
you can return, and compare before and after (last section).

Not tested with this camera yet: the driver facts come from the Linux source
and the vendor's drivers, the setup from NetworkManager's documentation.

## What to buy

- **2.4 GHz with two external antennas.** The camera uses only 2.4 GHz, at
  802.11g speeds. 5 GHz, Wi-Fi 6 and "AC1300" add nothing. Two antennas and a
  cable that lets you place them do.
- **A chip whose driver is already in the kernel.** Nothing to compile, and
  kernel updates don't break it.

| Adapter | Chip | Driver | USB ID | Notes |
|---|---|---|---|---|
| TP-Link Archer T4U Plus V1 | RTL8812BU | `rtw88_8822bu` | `2357:0115` | 2 antennas, 1 m cable |
| TP-Link Archer T4U Plus V2 | RTL8812AU | `rtw88_8812au` | `2357:010d`, `010e`, `010f` or `0122` | Same product, other chip |
| Alfa AWUS036ACM | MT7612U | `mt76x2u` | `0e8d:7612` | 2 removable antennas; oldest driver of the three |
| TP-Link Archer T2U Plus | RTL8811AU | `rtw88_8821au` | `2357:0120` | 1 antenna, USB 2.0, no cable; cheapest |

Use kernel 6.14 or later for the TP-Link models; the Alfa works since 4.19.
Check yours before buying (V2 shown as the example):

```bash
uname -r
modinfo -F filename rtw88_8812au             # a path ending in .ko or .ko.xz
modinfo -F alias rtw88_8812au | grep -i 2357 # must list the adapter's USB ID
ls /lib/firmware/rtw88/rtw8812a_fw.bin*      # 8822bu: rtw8822b_fw.bin, 8821au: rtw8821a_fw.bin
ls /lib/firmware/mediatek/mt7662*            # Alfa
```

Avoid:

- **TL-WN722N** sold as "good for Linux". Only V1 has the Atheros chip that
  earned that name; V2 and V3 are Realtek, with one antenna.
- **Nano adapters.** Their antenna is no better than the Pi's.
- **Listings with no model, version or chip**, or whose Linux instructions are
  "download and compile".

## Where to plug it

- **Use a black USB 2.0 port.** The camera needs a few Mbit/s. USB 3 radiates
  noise in the 2.4 GHz band: Intel measured nearly 20 dB more noise next to a
  USB 3 disk ([white paper](https://www.usb.org/sites/default/files/327216.pdf)).
- **Use a cable, 1 to 2 m.** It takes the antennas away from the Pi and any
  USB 3 device, and lets you put them where the camera is heard best: high, in
  the open, off metal, with a clear line to the camera. This may help more than
  the adapter itself.
- **Antennas parallel to each other and upright** to start with; then try other
  positions.
- **Power:** a Pi 5 gives its USB ports 600 mA in total, or 1.6 A with a 5 A
  supply. The Alfa draws up to about 380 mA; we found no figure for the
  TP-Links. After plugging in, `vcgencmd get_throttled` should say `0x0`.

## Set it up

For NetworkManager (Raspberry Pi OS). The existing camera connection stays
as the way back. Nothing here needs a restart.

**1. Plug it in and find its name.** It is the one on `usb`:

```bash
for p in /sys/class/net/*/phy80211; do
  i=$(basename "${p%/phy80211}")
  echo "$i  $(readlink -f /sys/class/net/$i/device | grep -oE 'usb|mmc' | head -1)  $(cat "$p/macaddress")"
done
ADAPTER=wlan1        # the name on the usb line
MAC=$(cat /sys/class/net/$ADAPTER/phy80211/macaddress)
nmcli -f NAME,TYPE,DEVICE,AUTOCONNECT con show
BUILTIN_CON=camera   # the name of your present camera connection
```

**2. Copy the camera connection for the adapter.** Tie it to the adapter's MAC
address, because `wlan0` and `wlan1` can swap at boot:

```bash
nmcli con clone "$BUILTIN_CON" camera-usb
nmcli con modify camera-usb connection.autoconnect no \
  connection.interface-name "" wifi.mac-address "$MAC"
```

**3. Stop other Wi-Fi connections from grabbing the built-in radio** once the
camera leaves it. For each other saved Wi-Fi you don't want in use (write down
which had `yes`):

```bash
nmcli con modify "<other wifi>" connection.autoconnect no
```

**4. Free the camera.** Cutting live video in the middle can lock the camera
until it is reset. Close the page and turn off event capture in Settings, then:

```bash
curl -s http://127.0.0.1:8090/dev/list     # wait for "busy": null
```

**5. Switch.** If the adapter fails to connect, this returns to the built-in one:

```bash
nmcli con down "$BUILTIN_CON"
nmcli con up camera-usb || nmcli con up "$BUILTIN_CON"
ip route get 192.168.169.1                 # must name the adapter
ping -c 5 192.168.169.1
```

Open the page and turn event capture back on. The gateway uses the camera's
address, not an interface name, so it needs no change. If you must restart
before step 6, unplug the adapter first: with it in, the names can swap and the
old connection may come up on it.

**6. Keep it**, once the comparison below is good:

```bash
nmcli con modify "$BUILTIN_CON" connection.autoconnect no
nmcli con modify camera-usb connection.autoconnect yes
```

To test this without restarting, repeat step 4, unplug the adapter, plug it
back in, wait 30 seconds and run `ip route get 192.168.169.1`. Then reopen the
page and turn event capture back on.

**Go back** at any time, after step 4 if the camera still answers:

```bash
nmcli con modify camera-usb connection.autoconnect no
nmcli con down camera-usb
BUILTIN=wlan0        # the name on the mmc line of step 1; run it again, it can change
nmcli con modify "$BUILTIN_CON" connection.interface-name "" \
  wifi.mac-address "$(cat /sys/class/net/$BUILTIN/phy80211/macaddress)"
nmcli con modify "$BUILTIN_CON" connection.autoconnect yes
nmcli con up "$BUILTIN_CON"
```

This ties the old connection to the built-in radio itself, so swapped names no
longer matter. Reopen the page and turn event capture back on. Then restore `autoconnect yes` on the connections
from step 3 and, if you return the adapter, `nmcli con delete camera-usb`.

## Did it help?

Do not compare dBm or ping: two chips report signal differently, and ping can
keep answering while video is frozen. Compare **seconds of frozen picture**.

1. Fix the adapter's final position first.
2. Watch live video for 20 minutes on each of: adapter, built-in, built-in,
   adapter. Do step 4 before each switch. That order evens out slow changes in the air. Add up the seconds
   of every freeze longer than 1 second.
3. **Keep it** if both adapter periods froze less than both built-in periods,
   and the adapter's total is at most half. **Otherwise return it.**
4. If the built-in periods had fewer than 5 freezes, the test says nothing:
   repeat it at a worse time of day.
