"""Single source of truth for OS / package-manager knowledge.

Everything here is pure: no subprocess, no network. The only I/O is :func:`load_config`
reading one small TOML file. Data from the SOURCE machine (os-release text, package names)
is untrusted: parse it with :func:`parse_os_release`, validate names with
``PkgBackend.name_re`` / ``install_argv`` before they get anywhere near a shell or argv.

Public API
----------
* ``PkgBackend`` / ``BACKENDS``  - one per package manager (pacman, apt, dnf, zypper, apk, xbps)
* ``OSProfile`` / ``list_profiles`` / ``get_profile``
* ``parse_os_release`` / ``detect_profile``
* ``Config`` / ``ConfigError`` / ``default_config_path`` / ``load_config`` / ``resolve_profiles``
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .sanitize import clean

# ---------------------------------------------------------------- limits
MAX_OSREL_BYTES = 64 * 1024
MAX_OSREL_LINES = 256
MAX_VALUE_LEN = 256
MAX_CONFIG_BYTES = 64 * 1024
MAX_LIST = 200
MAX_REGEX_LEN = 200
MAX_NAME_LEN = 255
INSTALL_CHUNK = 200            # names per install command
ID_RE = re.compile(r"[a-z0-9_-]{1,32}")
_OSID_RE = re.compile(r"[a-z0-9._-]{1,64}")
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

# Top-level $HOME directories that are better reinstalled (toolchains, version managers)
# than copied. Profiles inherit this; custom profiles add to it.
DEFAULT_REINSTALL: frozenset[str] = frozenset({
    ".cargo", ".rustup", ".nvm", ".npm", ".pyenv", ".gradle", ".m2", ".bun", ".deno", ".rbenv",
    ".gem", ".sdkman", ".yarn", ".pnpm-store", ".java", ".nuget", ".dotnet", ".conda",
    ".virtualenvs", ".wine"})

# ~/.config entries Omarchy provisions itself (moved here from inventory.OMARCHY_CONFIG).
OMARCHY_CONFIG: frozenset[str] = frozenset({
    "hypr", "omarchy", "uwsm", "waybar", "walker", "mako", "swayosd", "elephant", "alacritty",
    "kitty", "ghostty", "foot", "btop", "fastfetch", "lazygit", "systemd", "environment.d",
    "xdg-desktop-portal", "chromium", "brave", "gtk-3.0", "gtk-4.0", "fontconfig", "Typora", "imv",
    "mpv", "starship.toml"})

# Verbatim from the old inventory.ARTIX_RE (use .search).
_PACMAN_SYSTEM = re.compile(
    r"(-(openrc|runit|s6|dinit|suite66)$)|^(artix-|elogind|openrc$|runit$|s6|dinit$|66$|"
    r"linux(-lts|-zen|-hardened)?(-headers)?$|linux-firmware|base$|base-devel$|grub$|"
    r"efibootmgr$|os-prober$|(intel|amd)-ucode$|networkmanager$|connman$)")
_APT_SYSTEM = re.compile(
    r"^(linux-(image|headers|modules|kbuild|tools|generic|virtual|libc-dev|firmware|base)|grub|shim|"
    r"efibootmgr$|os-prober$|systemd|init$|sysvinit|openrc$|runit$|base-files$|base-passwd$|dpkg$|apt$|"
    r"network-manager$|netplan|intel-microcode$|amd64-microcode$|firmware-|initramfs-tools|dracut|"
    r"ubuntu-(minimal|standard|desktop|server|session|release-upgrader)|cloud-init$|snapd$|"
    r"debian-(archive-keyring|keyring)$)")
_DNF_SYSTEM = re.compile(
    r"^(kernel(-.*)?$|grub2|grub-|shim|efibootmgr$|os-prober$|systemd|dracut|fedora-(release|logos|"
    r"gpg-keys|repos)|rocky-|almalinux-|redhat-|centos-|basesystem$|filesystem$|setup$|glibc|rpm$|dnf|"
    r"microdnf|NetworkManager$|linux-firmware|microcode_ctl$|amd-ucode-firmware|intel-ucode|shim-|"
    r"anaconda)")
_ZYPPER_SYSTEM = re.compile(
    r"^(kernel(-.*)?$|grub2|shim|efibootmgr$|os-prober$|systemd|dracut|openSUSE-|patterns-|product-|"
    r"NetworkManager$|ucode-(intel|amd)$|libzypp$|zypper$|branding-|wicked|udev$|filesystem$|aaa_base)")
_APK_SYSTEM = re.compile(
    r"^(linux-|alpine-|busybox|musl|openrc|syslinux|grub|efibootmgr$|mkinitfs|apk-tools|baselayout|"
    r"networkmanager$|intel-ucode|amd-ucode)")
_XBPS_SYSTEM = re.compile(
    r"^(linux([0-9]+\.[0-9]+)?(-headers)?$|linux[0-9]+\.[0-9]+-|linux-firmware|linux-headers|base-|"
    r"void-|grub|efibootmgr$|os-prober$|runit|dracut$|eudev$|xbps$|intel-ucode|amd-ucode|"
    r"NetworkManager$|dhcpcd$)")

_AWK_ZYPPER = r"""awk -F'|' 'NR>2{gsub(/ /,"",$2);if($2!="")print $2}'"""
_APK_STRIP = r"sed 's/-[0-9][0-9A-Za-z._+~]*-r[0-9]*$//'"
_XBPS_STRIP = r"sed 's/-[^-]*$//'"


@dataclass(frozen=True)
class PkgBackend:
    """One package manager. All ``*_cmd`` are POSIX sh snippets printing one name per line.

    ``explicit_cmd`` / ``foreign_cmd`` run on the SOURCE (read-only); ``available_cmd`` /
    ``installed_cmd`` run LOCALLY on the target. Always filter their output with ``name_re``
    (or :meth:`valid_name`), and test system packages with :meth:`is_system`.
    """
    id: str
    label: str
    binaries: tuple[str, ...]          # executables whose presence implies this manager
    explicit_cmd: str
    foreign_cmd: str                   # "" when the manager has no notion of foreign packages
    available_cmd: str
    installed_cmd: str
    install_prefix: tuple[str, ...]    # argv up to and including the "--" guard
    name_re: re.Pattern[str]           # use .fullmatch
    system_re: re.Pattern[str]         # use .search (or is_system)
    foreign_helpers: tuple[str, ...] = ()   # AUR-style helpers, e.g. ("yay", "paru")

    def valid_name(self, name: str) -> bool:
        return isinstance(name, str) and len(name) <= MAX_NAME_LEN and bool(self.name_re.fullmatch(name))

    def is_system(self, name: str) -> bool:
        """True for packages never carried across (kernel, bootloader, base, init, firmware...)."""
        return bool(self.system_re.search(name))

    def install_argv(self, names: Iterable[str]) -> list[list[str]]:
        """argv lists (one per chunk of <= INSTALL_CHUNK names), de-duplicated, order kept.

        Raises ValueError if any name fails ``name_re``; ``--`` is always present so a name can
        never be parsed as an option. Returns [] for no names.
        """
        seen: dict[str, None] = {}
        for n in names:
            if not self.valid_name(n):
                raise ValueError(f"invalid {self.id} package name: {clean(str(n))[:80]!r}")
            seen.setdefault(n)
        uniq = list(seen)
        return [list(self.install_prefix) + uniq[i:i + INSTALL_CHUNK]
                for i in range(0, len(uniq), INSTALL_CHUNK)]


def _rx(p: str) -> re.Pattern[str]:
    return re.compile(p)


BACKENDS: dict[str, PkgBackend] = {b.id: b for b in (
    PkgBackend(
        "pacman", "pacman", ("pacman",),
        explicit_cmd="pacman -Qqe", foreign_cmd="pacman -Qqm",
        available_cmd="pacman -Slq", installed_cmd="pacman -Qq",
        install_prefix=("sudo", "pacman", "-S", "--needed", "--"),
        name_re=_rx(r"[a-z0-9@_+][a-z0-9@._+-]*"), system_re=_PACMAN_SYSTEM,
        foreign_helpers=("yay", "paru")),
    PkgBackend(
        "apt", "apt", ("apt-get", "apt"),
        explicit_cmd="apt-mark showmanual", foreign_cmd="",
        available_cmd="apt-cache pkgnames",
        installed_cmd="dpkg-query -W -f='${Package}\\n'",
        install_prefix=("sudo", "apt-get", "install", "-y", "--"),
        name_re=_rx(r"[a-z0-9][a-z0-9+.-]+"), system_re=_APT_SYSTEM),
    PkgBackend(
        "dnf", "dnf", ("dnf", "dnf5"),
        explicit_cmd=("dnf -q repoquery --userinstalled --qf '%{name}\\n' 2>/dev/null"
                      " || dnf -q history userinstalled 2>/dev/null"),
        foreign_cmd="",
        available_cmd="dnf -q repoquery --available --qf '%{name}\\n'",
        installed_cmd="rpm -qa --qf '%{NAME}\\n'",
        install_prefix=("sudo", "dnf", "install", "-y", "--"),
        name_re=_rx(r"[A-Za-z0-9_][A-Za-z0-9._+-]*"), system_re=_DNF_SYSTEM),
    PkgBackend(
        "zypper", "zypper", ("zypper",),
        explicit_cmd=("A=/var/lib/zypp/AutoInstalled; [ -r \"$A\" ] || A=/dev/null; "
                      "rpm -qa --qf '%{NAME}\\n' | sort -u | grep -vxF -f \"$A\""),
        foreign_cmd="",
        available_cmd=f"zypper --quiet --non-interactive search --type package | {_AWK_ZYPPER}",
        installed_cmd="rpm -qa --qf '%{NAME}\\n'",
        install_prefix=("sudo", "zypper", "--non-interactive", "install", "--"),
        name_re=_rx(r"[A-Za-z0-9_][A-Za-z0-9._+-]*"), system_re=_ZYPPER_SYSTEM),
    PkgBackend(
        "apk", "apk", ("apk",),
        explicit_cmd="sed 's/[=<>~].*//' /etc/apk/world", foreign_cmd="",
        available_cmd=f"apk list -a 2>/dev/null | sed 's/ .*//' | {_APK_STRIP}",
        installed_cmd="apk info",
        install_prefix=("sudo", "apk", "add", "--"),
        name_re=_rx(r"[A-Za-z0-9][A-Za-z0-9._+-]*"), system_re=_APK_SYSTEM),
    PkgBackend(
        "xbps", "xbps", ("xbps-install",),
        # xbps-query prints name-version; strip the version. A mis-strip only drops a package
        # later (it will not intersect with the available list), never injects anything.
        explicit_cmd=f"xbps-query -m | {_XBPS_STRIP}", foreign_cmd="",
        available_cmd=f"xbps-query -R -s '' | awk '{{print $2}}' | {_XBPS_STRIP}",
        installed_cmd=f"xbps-query -l | awk '{{print $2}}' | {_XBPS_STRIP}",
        install_prefix=("sudo", "xbps-install", "-y", "--"),
        name_re=_rx(r"[A-Za-z0-9_][A-Za-z0-9._+-]*"), system_re=_XBPS_SYSTEM),
)}

_BACKEND_FAMILY = {"pacman": "arch", "apt": "debian", "dnf": "rhel", "zypper": "suse",
                   "apk": "alpine", "xbps": "void"}
FAMILIES = ("arch", "debian", "rhel", "suse", "alpine", "void", "generic")


# ---------------------------------------------------------------- profiles
@dataclass(frozen=True)
class OSProfile:
    """A distro. ``backend is None`` means generic: copy files only, no package migration."""
    id: str
    name: str
    family: str                                   # one of FAMILIES
    backend: Optional[PkgBackend]
    init_hint: str = "systemd"
    managed_config: frozenset[str] = frozenset()  # ~/.config names the distro provisions itself
    managed_label: str = ""                       # note shown for them; default "managed by <name>"
    reinstall: frozenset[str] = DEFAULT_REINSTALL  # $HOME dirs better reinstalled than copied
    extra_system_re: Optional[re.Pattern[str]] = field(default=None, compare=False)

    @property
    def managed_note(self) -> str:
        return self.managed_label or f"managed by {self.name}"

    def is_system(self, name: str) -> bool:
        """System/base package never carried across (backend rules + this distro's extras)."""
        if self.backend is not None and self.backend.is_system(name):
            return True
        return bool(self.extra_system_re and self.extra_system_re.search(name))


def _p(id_: str, name: str, backend: str | None, init: str = "systemd", extra: str | None = None,
       managed: Iterable[str] = (), label: str = "") -> OSProfile:
    return OSProfile(id_, name, _BACKEND_FAMILY.get(backend or "", "generic"),
                     BACKENDS[backend] if backend else None, init, frozenset(managed), label,
                     DEFAULT_REINSTALL, re.compile(extra) if extra else None)


_BUILTIN: tuple[OSProfile, ...] = (
    _p("arch", "Arch Linux", "pacman"),
    _p("artix", "Artix Linux", "pacman", "openrc/runit/s6/dinit"),
    _p("omarchy", "Omarchy", "pacman", managed=OMARCHY_CONFIG, label="managed by Omarchy"),
    _p("manjaro", "Manjaro", "pacman", extra=r"^(manjaro-|mhwd|linux[0-9]+)"),
    _p("endeavouros", "EndeavourOS", "pacman", extra=r"^(endeavouros-|eos-)"),
    _p("cachyos", "CachyOS", "pacman", extra=r"^(cachyos-|linux-cachyos)"),
    _p("debian", "Debian", "apt"),
    _p("ubuntu", "Ubuntu", "apt"),
    _p("linuxmint", "Linux Mint", "apt", extra=r"^(mint|linuxmint)"),
    _p("pop", "Pop!_OS", "apt", extra=r"^(pop-|system76-)"),
    _p("fedora", "Fedora", "dnf"),
    _p("rhel", "RHEL family (Rocky/Alma/CentOS/RHEL)", "dnf"),
    _p("opensuse", "openSUSE", "zypper"),
    _p("alpine", "Alpine Linux", "apk", "openrc"),
    _p("void", "Void Linux", "xbps", "runit"),
    _p("generic", "Other Linux (files only)", None, "unknown"),
)
_BUILTIN_BY_ID = {p.id: p for p in _BUILTIN}


def list_profiles(custom: Iterable[OSProfile] = ()) -> list[OSProfile]:
    """Built-ins in display order, then custom ones; a custom id overrides a built-in in place."""
    by_id = {p.id: p for p in _BUILTIN}
    for p in custom:
        by_id[p.id] = p
    return list(by_id.values())


def get_profile(profile_id: str, custom: Iterable[OSProfile] = ()) -> OSProfile:
    """Look up by id (custom profiles first). Raises ValueError listing the valid ids."""
    for p in custom:
        if p.id == profile_id:
            return p
    if isinstance(profile_id, str) and profile_id in _BUILTIN_BY_ID:
        return _BUILTIN_BY_ID[profile_id]
    valid = ", ".join(p.id for p in list_profiles(custom))
    raise ValueError(f"unknown OS profile {clean(str(profile_id))[:40]!r}; valid ids: auto, {valid}")


# ---------------------------------------------------------------- os-release
def _unquote(v: str) -> str:
    v = v.strip()
    if not v:
        return ""
    q = v[0]
    if q in "\"'":
        out, i = [], 1
        while i < len(v):
            c = v[i]
            if c == q:
                break
            if c == "\\" and q == '"' and i + 1 < len(v) and v[i + 1] in '"\\$`':
                i += 1
                c = v[i]
            out.append(c)
            i += 1
        return "".join(out)
    return v.split("#", 1)[0].split()[0] if v.split("#", 1)[0].split() else ""


def parse_os_release(text: str) -> dict[str, str]:
    """Parse os-release(5) text from an untrusted machine. Never raises.

    Size-capped, last duplicate key wins, control chars cleaned, values <= 256 chars.
    """
    if not isinstance(text, str):
        return {}
    out: dict[str, str] = {}
    lines = text[:MAX_OSREL_BYTES].replace("\r", "\n").split("\n")
    for line in lines[:MAX_OSREL_LINES]:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not _KEY_RE.fullmatch(key):
            continue
        out[key] = clean(_unquote(val))[:MAX_VALUE_LEN]
    return out


# ID -> built-in profile id
_ID_MAP = {
    "arch": "arch", "artix": "artix", "omarchy": "omarchy", "manjaro": "manjaro",
    "endeavouros": "endeavouros", "cachyos": "cachyos", "debian": "debian", "ubuntu": "ubuntu",
    "linuxmint": "linuxmint", "pop": "pop", "fedora": "fedora", "rhel": "rhel", "rocky": "rhel",
    "almalinux": "rhel", "centos": "rhel", "ol": "rhel", "opensuse": "opensuse",
    "opensuse-leap": "opensuse", "opensuse-tumbleweed": "opensuse", "suse": "opensuse",
    "sles": "opensuse", "alpine": "alpine", "void": "void",
}
_BACKEND_DEFAULT = {"pacman": "arch", "apt": "debian", "dnf": "fedora", "zypper": "opensuse",
                    "apk": "alpine", "xbps": "void"}


def detect_profile(os_release_text: str, available_cmds: Optional[set[str]] = None, *,
                   omarchy: bool = False) -> OSProfile:
    """Pick a built-in profile: ID, then each ID_LIKE token, then package-manager binaries, else generic.

    ``omarchy=True`` (caller saw Omarchy markers such as ~/.config/omarchy) upgrades an Arch-family
    match to ``omarchy``. Unknown or hostile input never raises.
    """
    try:
        info = parse_os_release(os_release_text)
        like = info.get("ID_LIKE", "").lower().split()[:16]
        for tok in [info.get("ID", "").lower(), *like]:
            pid = _ID_MAP.get(tok) if _OSID_RE.fullmatch(tok) else None
            if pid:
                if omarchy and _BUILTIN_BY_ID[pid].family == "arch":
                    return _BUILTIN_BY_ID["omarchy"]
                return _BUILTIN_BY_ID[pid]
        have = set(available_cmds or ())
        for bid, b in BACKENDS.items():
            if have.intersection(b.binaries):
                pid = _BACKEND_DEFAULT[bid]
                if omarchy and bid == "pacman":
                    pid = "omarchy"
                return _BUILTIN_BY_ID[pid]
    except Exception:  # noqa: BLE001 - detection must never take the app down
        pass
    return _BUILTIN_BY_ID["generic"]


# ---------------------------------------------------------------- config
class ConfigError(ValueError):
    """Bad user configuration; the message is user-presentable (includes the file path)."""


@dataclass(frozen=True)
class Config:
    source_os: str = "auto"
    target_os: str = "auto"
    profiles: tuple[OSProfile, ...] = ()


def default_config_path() -> Path:
    """$XDG_CONFIG_HOME/artix-migrate/config.toml (if absolute), else ~/.config/artix-migrate/config.toml."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".config"
    return base / "artix-migrate" / "config.toml"


def validate_regex(pat: object, what: str = "regex") -> re.Pattern[str]:
    """Compile a user regex with simple anti-ReDoS limits. Raises ValueError."""
    if not isinstance(pat, str) or not pat:
        raise ValueError(f"{what} must be a non-empty string")
    if len(pat) > MAX_REGEX_LEN:
        raise ValueError(f"{what} longer than {MAX_REGEX_LEN} characters")
    if re.search(r"\\[1-9k]", pat) or re.search(r"\(\?(?!:)", pat):
        raise ValueError(f"{what}: backreferences and lookarounds/inline flags are not allowed")
    stack: list[list[bool]] = []        # per open group: [has_quantifier_or_alternation]
    groups = quants = 0
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            i += 1
            if i < n and pat[i] == "^":
                i += 1
            if i < n and pat[i] == "]":
                i += 1
            while i < n and pat[i] != "]":
                i += 2 if pat[i] == "\\" else 1
            i += 1
            continue
        if c == "(":
            groups += 1
            stack.append([False])
        elif c in "*+?{|":
            if c != "|":
                quants += 1
            if stack:
                stack[-1][0] = True
        elif c == ")" and stack:
            risky = stack.pop()[0]
            if risky and i + 1 < n and pat[i + 1] in "*+{":
                raise ValueError(f"{what}: nested/ambiguous repetition is not allowed")
            if risky and stack:
                stack[-1][0] = True
        i += 1
    if groups > 8 or quants > 16:
        raise ValueError(f"{what} is too complex (max 8 groups, 16 quantifiers)")
    try:
        return re.compile(pat)
    except (re.error, RecursionError, OverflowError) as e:
        raise ValueError(f"{what} does not compile: {e}") from None


def _dirnames(val: object, what: str) -> frozenset[str]:
    if not isinstance(val, list):
        raise ValueError(f"{what} must be a list of directory names")
    if len(val) > MAX_LIST:
        raise ValueError(f"{what} has more than {MAX_LIST} entries")
    out = set()
    for x in val:
        if (not isinstance(x, str) or not x or len(x) > MAX_NAME_LEN or x in (".", "..")
                or "/" in x or "\\" in x or clean(x) != x or "\n" in x):
            raise ValueError(f"{what}: bad name {clean(str(x))[:40]!r} (no path separators or control chars)")
        out.add(x)
    return frozenset(out)


def _table(d: dict, key: str, allowed: set[str], what: str) -> dict:
    if key not in d:
        return {}
    t = d[key]
    if not isinstance(t, dict):
        raise ValueError(f"[{key}] must be a table")
    bad = set(t) - allowed
    if bad:
        raise ValueError(f"unknown key(s) in {what}: {', '.join(sorted(clean(str(b))[:30] for b in bad))}")
    return t


def _parse_profile(t: object) -> OSProfile:
    if not isinstance(t, dict):
        raise ValueError("[[profile]] entries must be tables")
    allowed = {"id", "name", "backend", "family", "init", "managed_config", "managed_label",
               "reinstall", "extra_system_re"}
    bad = set(t) - allowed
    if bad:
        raise ValueError(f"unknown key(s) in [[profile]]: {', '.join(sorted(clean(str(b))[:30] for b in bad))}")
    pid = t.get("id")
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid):
        raise ValueError(f"[[profile]] id must match [a-z0-9_-]{{1,32}} (got {clean(str(pid))[:40]!r})")
    name = t.get("name", pid)
    if not isinstance(name, str) or not name or len(name) > 64 or clean(name) != name:
        raise ValueError(f"profile {pid}: name must be a short plain string")
    be = t.get("backend")
    if be is not None and (not isinstance(be, str) or be not in BACKENDS):
        raise ValueError(f"profile {pid}: backend must be one of {', '.join(BACKENDS)}")
    family = t.get("family", _BACKEND_FAMILY.get(be or "", "generic"))
    if family not in FAMILIES:
        raise ValueError(f"profile {pid}: family must be one of {', '.join(FAMILIES)}")
    init = t.get("init", "unknown")
    if not isinstance(init, str) or len(init) > 32 or clean(init) != init:
        raise ValueError(f"profile {pid}: init must be a short plain string")
    label = t.get("managed_label", "")
    if not isinstance(label, str) or len(label) > 64 or clean(label) != label:
        raise ValueError(f"profile {pid}: managed_label must be a short plain string")
    managed = _dirnames(t.get("managed_config", []), f"profile {pid}: managed_config")
    reinstall = DEFAULT_REINSTALL | _dirnames(t.get("reinstall", []), f"profile {pid}: reinstall")
    extra = validate_regex(t["extra_system_re"], f"profile {pid}: extra_system_re") \
        if "extra_system_re" in t else None
    return OSProfile(pid, name, family, BACKENDS[be] if be else None, init, managed, label,
                     reinstall, extra)


def load_config(path: str | os.PathLike | None = None) -> Config:
    """Load the TOML config. Missing file -> defaults. Any problem -> ConfigError (never a traceback)."""
    p = Path(path) if path is not None else default_config_path()
    try:
        with open(p, "rb") as f:
            raw = f.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        return Config()
    except OSError as e:
        raise ConfigError(f"{p}: cannot read config: {e.strerror or e}") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError(f"{p}: config file larger than {MAX_CONFIG_BYTES} bytes")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError) as e:
        raise ConfigError(f"{p}: invalid TOML: {e}") from None
    try:
        src = _table(data, "source", {"os"}, "[source]")
        tgt = _table(data, "target", {"os"}, "[target]")
        raw_profiles = data.get("profile", [])
        if not isinstance(raw_profiles, list):
            raise ValueError("profile must be an array of tables ([[profile]])")
        if len(raw_profiles) > 64:
            raise ValueError("too many [[profile]] entries (max 64)")
        profiles = tuple(_parse_profile(t) for t in raw_profiles)
        ids = [x.id for x in profiles]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate [[profile]] id")
        vals = []
        for tab, label in ((src, "source"), (tgt, "target")):
            v = tab.get("os", "auto")
            if not isinstance(v, str):
                raise ValueError(f"[{label}] os must be a string")
            if v != "auto":
                get_profile(v, profiles)
            vals.append(v)
    except ValueError as e:
        raise ConfigError(f"{p}: {e}") from None
    return Config(vals[0], vals[1], profiles)


def resolve_profiles(cli_source: Optional[str], cli_target: Optional[str], config: Config,
                     detected_source: Optional[OSProfile],
                     detected_target: Optional[OSProfile]) -> tuple[OSProfile, OSProfile]:
    """Precedence per side: CLI flag > config file > detected. ``None`` means "not given" and
    ``"auto"`` means "detect" (an explicit CLI ``auto`` therefore overrides the config file).
    A missing detection falls back to ``generic``. Raises ValueError for unknown ids."""
    generic = _BUILTIN_BY_ID["generic"]

    def pick(cli: Optional[str], cfg: str, detected: Optional[OSProfile]) -> OSProfile:
        choice = cli if cli is not None else cfg
        if choice == "auto":
            return detected or generic
        return get_profile(choice, config.profiles)

    return (pick(cli_source, config.source_os, detected_source),
            pick(cli_target, config.target_os, detected_target))
