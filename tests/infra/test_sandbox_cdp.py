import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "infra" / "docker" / "sandbox-entrypoint.sh"
DOCKERFILE = ROOT / "infra" / "docker" / "Dockerfile.sandbox"


def test_jedes_chromium_bekommt_cdp():
    text = ENTRYPOINT.read_text()
    starts = [z for z in text.splitlines() if re.match(r"\s*chromium\b", z)]
    assert starts, "kein chromium-Start gefunden"
    # jede Startzeile nutzt die gemeinsame Variable statt eigener Flags
    assert all("$CDP_FLAGS" in z or "${CDP_FLAGS}" in z for z in starts)


def test_cdp_nur_mit_schalter_und_weiterleiter():
    text = ENTRYPOINT.read_text()
    assert 'if [ "$ENABLE_CDP" = "true" ]' in text
    assert "--remote-debugging-port=9222" in text
    assert "socat TCP-LISTEN:9223,fork,reuseaddr TCP:127.0.0.1:9222" in text


def test_socat_im_image():
    assert re.search(r"^\s+socat\s*\\?$", DOCKERFILE.read_text(), re.M)
