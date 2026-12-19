"""Group related connections without treating every neighbouring wire as a guide."""
from dataclasses import dataclass
import re

from .placement_plan import pair_nets
from .sch_plan import GROUND, SUPPLY


@dataclass(frozen=True)
class TraceProfile:
    group: tuple | None = None
    power: bool = False
    sensitive: bool = False


_POWER = re.compile(r"^(?:POWER|PWR|VIN|VOUT|VREG|VBAT|BAT|SW|LX|[AD]VDD|[AD]VCC)\d*$")
_SENSITIVE = re.compile(
    r"^(?:USB|ETH|ETHERNET|RMII|RGMII|MII|MDI|PCIE|HDMI|LVDS|DDR|SDIO|QSPI|RF|HS|HIGHSPEED|"
    r"\w*CLK|SCK|CLOCK|XTAL|OSC|ADC|DAC|AIN|ANALOG|SENSE|VREF|FB)\d*$")
_BUS = re.compile(r"^(.*?)(SPI|I2C|UART|USART|I2S|QSPI|SDIO|RMII|RGMII)(\d*)(?:_|$)")
_SIGNALS = {"SCL": "I2C", "SDA": "I2C", "MISO": "SPI", "MOSI": "SPI", "SCK": "SPI",
            "SCLK": "SPI", "CS": "SPI", "TX": "UART", "RX": "UART", "TXD": "UART", "RXD": "UART"}


def _bus(name):
    if match := _BUS.match(name):
        return ("bus", *match.groups())
    if match := re.fullmatch(r"(.*?)(SDA|SCL|MISO|MOSI|SCK|SCLK|CS|TXD?|RXD?)(\d*)", name):
        prefix, signal, index = match.groups()
        return ("bus", prefix, _SIGNALS[signal], index)
    # Indexed buses such as D0, DATA_1 or ADDR[2]. Exclude anonymous EAGLE nets.
    if match := re.fullmatch(r"([A-Z][A-Z0-9_]*?)_?(?:\d+|\[\d+\])", name):
        return ("index", match[1])


def trace_profiles(root, policies=None):
    board = root.find("./drawing/board")
    classes = {c.get("number"): c.get("name", "") for c in board.findall("./classes/class")}
    signals = {s.get("name"): s for s in board.findall("./signals/signal") if s.get("name")}
    pairs = pair_nets(signals)
    profiles = {}
    for name, signal in signals.items():
        policy = (policies or {}).get(name, {})
        label = classes.get(signal.get("class", "0"), "")
        description = re.sub(r"HIGH[ _-]+SPEED", "HIGHSPEED", (name + " " + label).upper())
        tokens = re.split(r"[^A-Z0-9.+]+", description)
        power = any(GROUND.match(t) or SUPPLY.match(t) or _POWER.match(t) for t in tokens)
        sensitive = (policy.get("sensitive", False) or name in pairs
                     or any(_SENSITIVE.match(t) for t in tokens))
        if "route_group" in policy:
            group = ("explicit", policy["route_group"])
        elif name in pairs:
            group = ("pair", pairs[name])
        else:
            group = _bus(name.upper())
            if not group and not (power or sensitive):
                refs = {c.get("element") for c in signal.findall("contactref")}
                if len(refs) == 2:
                    group = ("parts", *sorted(refs))
        profiles[name] = TraceProfile(group, power, sensitive)
    return profiles


def _middle_out(items, ends):
    """Anchor parallel runs in the middle to limit the longest fan-in at either end."""
    a, b = ends(items[0])
    dx, dy = b[0] - a[0], b[1] - a[1]
    offsets = []
    span_squared = dx * dx + dy * dy
    for index, item in enumerate(items):
        p, q = ends(item)
        x, y = q[0] - p[0], q[1] - p[1]
        # Project both endpoints onto the first run. Require parallel lines
        # spanning its midpoint, regardless of which pad was listed first.
        start = (p[0] - a[0]) * dx + (p[1] - a[1]) * dy
        end = start + dx * x + dy * y
        if (abs(dx * y - dy * x) > 1e-6 or
                not min(start, end) < span_squared / 2 < max(start, end)):
            return items
        offsets.append((dx * p[1] - dy * p[0], index))
    parallel = [items[i] for _, i in sorted(offsets)]
    center = len(items) // 2
    return [parallel[i] for i in sorted(range(len(items)), key=lambda i: abs(i - center))]


def grouped(items, profiles, net, rank, ends=None):
    """Keep the first member's position within a priority/constraint tier."""
    buckets = {}
    for index, item in enumerate(items):
        profile = profiles.get(net(item))
        group = profile.group if profile and not profile.power else None
        buckets.setdefault((rank(item), group or index), []).append(item)
    ordered = []
    for bucket in buckets.values():
        if (ends and len(bucket) >= 3 and len({net(item) for item in bucket}) == len(bucket)
                and not any(profiles[net(item)].sensitive for item in bucket)):
            bucket = _middle_out(bucket, ends)
        ordered.extend(bucket)
    return ordered
