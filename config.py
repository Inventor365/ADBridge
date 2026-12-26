import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import List

USER_DATA_DIR = os.path.join(os.path.expanduser("~"), ".adbridge")
CONFIG_PATH = os.path.join(USER_DATA_DIR, "config.json")


@dataclass
class ServerProfile:
    name: str = "Default SSH Server"
    host: str = ""
    port: int = 22
    username: str = ""
    password: str = ""
    key_path: str = ""
    remote_adb_port: int = 5037
    local_adb_port: int = 5037
    auto_reconnect: bool = True
    block_remote_kill: bool = True
    lock_selected_device: bool = False


@dataclass
class AppConfig:
    active_profile: str = "Default SSH Server"
    selected_device_serial: str = ""
    auto_connect_on_startup: bool = False
    minimize_to_tray: bool = False
    recent_wireless: List[str] = field(default_factory=list)
    unshared_serials: List[str] = field(default_factory=list)  # local devices hidden from the server
    profiles: List[ServerProfile] = field(default_factory=lambda: [ServerProfile()])

    def get_active_profile(self) -> ServerProfile:
        for p in self.profiles:
            if p.name == self.active_profile:
                return p
        if not self.profiles:
            default = ServerProfile()
            self.profiles.append(default)
        self.active_profile = self.profiles[0].name
        return self.profiles[0]

    def upsert_profile(self, profile: ServerProfile) -> None:
        for i, p in enumerate(self.profiles):
            if p.name == profile.name:
                self.profiles[i] = profile
                self.active_profile = profile.name
                return
        self.profiles.append(profile)
        self.active_profile = profile.name

    def remember_wireless(self, addr: str, limit: int = 8) -> None:
        addr = addr.strip()
        if not addr:
            return
        self.recent_wireless = [a for a in self.recent_wireless if a != addr]
        self.recent_wireless.insert(0, addr)
        del self.recent_wireless[limit:]

    def delete_profile(self, name: str) -> bool:
        if len(self.profiles) <= 1:
            return False
        self.profiles = [p for p in self.profiles if p.name != name]
        if self.active_profile == name:
            self.active_profile = self.profiles[0].name
        return True


def parse_ssh_command(ssh_str: str) -> dict:
    """
    Parse an SSH command or connection string such as:
      - 'ssh user@example.com -p 2222'
      - 'ssh -p22 user@192.168.1.10'
      - 'user@example.com:22'
      - 'example.com'
    Returns a dict with parsed keys: {'username', 'host', 'port'} (only those present).
    """
    text = ssh_str.strip()
    if not text:
        return {}

    result = {}

    # Match -p <port> or -p<port>
    port_match = re.search(r"(?:^|\s)-p\s*(\d+)(?:\s|$)", text)
    if port_match:
        result["port"] = int(port_match.group(1))
        text = text[: port_match.start()] + " " + text[port_match.end() :]

    # Match -i <identity_file>
    key_match = re.search(r"(?:^|\s)-i\s+([^\s]+)(?:\s|$)", text)
    if key_match:
        result["key_path"] = key_match.group(1).strip("\"'")
        text = text[: key_match.start()] + " " + text[key_match.end() :]

    # Remove leading 'ssh' command if present
    text = re.sub(r"^ssh\s+", "", text.strip(), flags=re.IGNORECASE)

    # Look for [user@]host[:port] token
    tokens = [t for t in text.split() if not t.startswith("-")]
    if tokens:
        target = tokens[0]
        if "@" in target:
            user_part, host_part = target.split("@", 1)
            if user_part:
                result["username"] = user_part
        else:
            host_part = target

        if ":" in host_part and not host_part.startswith("["):
            h, p = host_part.rsplit(":", 1)
            if p.isdigit():
                result["host"] = h
                result.setdefault("port", int(p))
            else:
                result["host"] = host_part
        else:
            result["host"] = host_part

    return result


def load_config() -> AppConfig:
    os.makedirs(USER_DATA_DIR, exist_ok=True)
    if not os.path.exists(CONFIG_PATH):
        cfg = AppConfig()
        save_config(cfg)
        return cfg
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        profiles = []
        for p in raw.get("profiles", []):
            valid_keys = {k: v for k, v in p.items() if k in ServerProfile.__dataclass_fields__}
            profiles.append(ServerProfile(**valid_keys))
        if not profiles:
            profiles = [ServerProfile()]
        return AppConfig(
            active_profile=raw.get("active_profile", profiles[0].name),
            selected_device_serial=raw.get("selected_device_serial", ""),
            auto_connect_on_startup=raw.get("auto_connect_on_startup", False),
            minimize_to_tray=raw.get("minimize_to_tray", False),
            recent_wireless=[str(a) for a in raw.get("recent_wireless", []) if a],
            unshared_serials=[str(a) for a in raw.get("unshared_serials", []) if a],
            profiles=profiles,
        )
    except Exception:
        cfg = AppConfig()
        save_config(cfg)
        return cfg


def save_config(cfg: AppConfig) -> None:
    os.makedirs(USER_DATA_DIR, exist_ok=True)
    data = {
        "active_profile": cfg.active_profile,
        "selected_device_serial": cfg.selected_device_serial,
        "auto_connect_on_startup": cfg.auto_connect_on_startup,
        "minimize_to_tray": cfg.minimize_to_tray,
        "recent_wireless": cfg.recent_wireless,
        "unshared_serials": cfg.unshared_serials,
        "profiles": [asdict(p) for p in cfg.profiles],
    }
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    try:
        if os.name != "nt":
            os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass
