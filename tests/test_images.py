"""Images sized to OpenAI's `detail` rules before they reach a model.

Nothing sized them: a 12 MP phone photo went to the runtime as it came, and
a vision model turns pixels into tokens in the same memory the model lives
in. The arithmetic is checked against the examples OpenAI publishes in its
own guide, and everything else against real images made here, decoded back
to see what the model would actually receive. The last tests put a fake
model on a real socket and read the image out of the request it got.
"""

import base64
import io
import json
import struct
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from central import images  # noqa: E402
from central.images import ImageError, patches, target_size  # noqa: E402


# ---- the arithmetic, against OpenAI's published examples ----

def test_a_1024_square_at_high_is_untouched_and_is_1024_patches():
    """The guide's own example: 1024 x 1024 at high is 1024 patches."""
    assert target_size(1024, 1024, "high") == (1024, 1024)
    assert patches(1024, 1024) == 1024


def test_a_6000_square_at_original_is_refused():
    """The guide's example: 6000 x 6000 at original is 35,344 patches,
    over the 30,000 limit, and is rejected rather than resized."""
    assert patches(6000, 6000) == 35344
    with pytest.raises(ImageError, match="detail=high"):
        target_size(6000, 6000, "original")


def test_the_same_square_at_high_fits_in_exactly_2500_patches():
    """And at high the guide says it fits at 2,500 patches. Exactly 2,500:
    fewer would mean resolution thrown away for nothing."""
    size = target_size(6000, 6000, "high")
    assert size == (1600, 1600)
    assert patches(*size) == 2500


def test_low_fits_in_512():
    assert target_size(4000, 3000, "low") == (512, 384)
    assert target_size(3000, 4000, "low") == (384, 512)


def test_auto_is_high():
    """The one deliberate departure: OpenAI's newest models treat auto as
    original, which on a laptop is the out-of-memory case."""
    for size in ((4000, 3000), (6000, 6000), (800, 600)):
        assert target_size(*size, "auto") == target_size(*size, "high")


def test_nothing_is_ever_enlarged():
    for detail in images.DETAILS:
        assert target_size(100, 50, detail) == (100, 50)


SIZES = [(4000, 3000), (3000, 4000), (8000, 6000), (1920, 1080), (2049, 2049),
         (10000, 100), (100, 10000), (65535, 64), (2048, 2048), (1601, 1601),
         (4032, 3024), (1170, 2532), (2500, 2500), (7, 9000)]


@pytest.mark.parametrize("width,height", SIZES)
def test_high_respects_both_limits(width, height):
    w, h = target_size(width, height, "high")
    assert 1 <= w <= 2048 and 1 <= h <= 2048
    assert patches(w, h) <= 2500


@pytest.mark.parametrize("width,height", SIZES)
def test_high_does_not_shrink_more_than_it_must(width, height):
    """One more pixel on the long side would break a limit. A resize that
    scales by some safe factor passes every other test here and quietly
    throws resolution away; this is the test that catches it."""
    w, h = target_size(width, height, "high")
    if (w, h) == (width, height):
        return
    long_side, short_side = max(width, height), min(width, height)
    bigger_long = max(w, h) + 1
    bigger_short = max(1, short_side * bigger_long // long_side)
    bigger = (bigger_long, bigger_short) if width >= height else (bigger_short, bigger_long)
    assert (max(bigger) > 2048 or patches(*bigger) > 2500
            or bigger[0] > width or bigger[1] > height)


@pytest.mark.parametrize("width,height", SIZES)
def test_the_aspect_ratio_survives(width, height):
    w, h = target_size(width, height, "high")
    # rounding down the short side costs at most one pixel of it
    assert abs(w * height - h * width) <= max(width, height)


# ---- real images ----

def _data_url(img, fmt, **save):
    buf = io.BytesIO()
    img.save(buf, format=fmt, **save)
    mime = {"JPEG": "jpeg", "PNG": "png", "WEBP": "webp", "GIF": "gif", "BMP": "bmp"}[fmt]
    return f"data:image/{mime};base64,{base64.b64encode(buf.getvalue()).decode()}"


def _messages(*urls, detail=None):
    parts = [{"type": "text", "text": "what is this?"}]
    for url in urls:
        image = {"url": url}
        if detail is not None:
            image["detail"] = detail
        parts.append({"type": "image_url", "image_url": image})
    return [{"role": "user", "content": parts}]


def _sent(messages, n=0):
    """The image the model would receive, decoded."""
    parts = [p for p in messages[0]["content"] if p["type"] == "image_url"]
    url = parts[n]["image_url"]["url"]
    header, data = url.split(",", 1)
    img = Image.open(io.BytesIO(base64.b64decode(data)))
    img.load()
    return header, img


def _photo(width, height):
    """Noise, not a flat colour: a flat image compresses to nothing and hides
    any size problem a real photo would show."""
    return Image.frombytes("RGB", (width, height), _noise(width * height * 3))


def _noise(n):
    out = bytearray(n)
    x = 12345
    for i in range(0, n, 4096):
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        out[i:i + 4096] = (x.to_bytes(4, "little") * 1024)[: min(4096, n - i)]
    return bytes(out)


def test_an_image_that_fits_passes_byte_for_byte():
    """No re-encoding when there is nothing to do: not one bit of quality
    lost and no CPU spent on the common case, a screenshot."""
    url = _data_url(_photo(640, 480), "PNG")
    messages = images.prepare(_messages(url))
    assert messages[0]["content"][1]["image_url"]["url"] is url


def test_a_phone_photo_reaches_the_model_at_high_size():
    url = _data_url(_photo(4000, 3000), "JPEG", quality=85)
    messages = images.prepare(_messages(url))
    header, img = _sent(messages)
    assert img.size == target_size(4000, 3000, "high")
    assert patches(*img.size) <= 2500
    assert header == "data:image/jpeg;base64", "a photo stays a JPEG"
    assert len(messages[0]["content"][1]["image_url"]["url"]) < len(url)


def test_low_sends_512():
    url = _data_url(_photo(4000, 3000), "JPEG")
    _, img = _sent(images.prepare(_messages(url, detail="low")))
    assert img.size == (512, 384)


def test_original_sends_every_pixel():
    url = _data_url(_photo(3000, 2000), "JPEG")
    messages = images.prepare(_messages(url, detail="original"))
    assert messages[0]["content"][1]["image_url"]["url"] is url


def test_a_rotated_phone_photo_arrives_upright():
    """Phones store the sensor's landscape pixels and an EXIF tag saying
    "turn this". Re-encoding drops the tag, so without applying it first the
    model would get the portrait photo lying on its side."""
    img = _photo(4000, 3000)
    exif = Image.Exif()
    exif[0x0112] = 6                                  # rotate 90 clockwise
    url = _data_url(img, "JPEG", exif=exif.tobytes())
    _, sent = _sent(images.prepare(_messages(url)))
    w, h = target_size(4000, 3000, "high")
    assert sent.size == (h, w), "portrait, as the person saw it"


def test_webp_is_converted_even_when_it_fits():
    """llama.cpp decodes with stb_image, which cannot read WEBP: a WEBP that
    passed through untouched died in the runtime."""
    url = _data_url(_photo(64, 48), "WEBP")
    header, img = _sent(images.prepare(_messages(url)))
    assert header == "data:image/png;base64"
    assert img.size == (64, 48)


def test_transparency_survives_a_resize():
    img = Image.new("RGBA", (3000, 3000), (10, 20, 30, 0))
    url = _data_url(img, "PNG")
    header, sent = _sent(images.prepare(_messages(url)))
    assert header == "data:image/png;base64"
    assert sent.mode == "RGBA"
    assert sent.size == (1600, 1600)


def test_a_still_gif_is_accepted():
    url = _data_url(_photo(100, 100).convert("P"), "GIF")
    images.prepare(_messages(url))


def test_an_animated_gif_is_refused():
    # visibly different frames: Pillow merges identical ones when saving, and
    # an "animated" GIF of identical frames comes out as a single still
    frames = [Image.new("RGB", (32, 32), c)
              for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100)
    assert Image.open(io.BytesIO(buf.getvalue())).n_frames == 3, "the fixture is not animated"
    url = "data:image/gif;base64," + base64.b64encode(buf.getvalue()).decode()
    with pytest.raises(ImageError, match="animated"):
        images.prepare(_messages(url))


def test_a_format_outside_openais_list_is_refused_by_name():
    url = _data_url(_photo(32, 32), "BMP")
    with pytest.raises(ImageError, match="BMP"):
        images.prepare(_messages(url))


def test_broken_base64_is_refused():
    with pytest.raises(ImageError, match="base64"):
        images.prepare(_messages("data:image/png;base64,@@@not-base64@@@"))


def test_bytes_that_are_not_an_image_are_refused():
    url = "data:image/png;base64," + base64.b64encode(b"hello, world" * 50).decode()
    with pytest.raises(ImageError, match="could not be read"):
        images.prepare(_messages(url))


def test_a_data_url_without_base64_is_refused():
    with pytest.raises(ImageError, match="base64 data URL"):
        images.prepare(_messages("data:image/png,rawbytes"))


def test_an_unknown_detail_is_refused():
    url = _data_url(_photo(32, 32), "PNG")
    with pytest.raises(ImageError, match="detail must be one of"):
        images.prepare(_messages(url, detail="ultra"))


def test_the_error_names_which_image():
    good = _data_url(_photo(32, 32), "PNG")
    bad = _data_url(_photo(32, 32), "BMP")
    with pytest.raises(ImageError, match="image 2"):
        images.prepare(_messages(good, bad))


def test_a_bare_string_image_url_is_handled():
    """Some clients send `"image_url": "data:…"` instead of an object."""
    url = _data_url(_photo(4000, 3000), "JPEG")
    messages = [{"role": "user", "content": [{"type": "image_url", "image_url": url}]}]
    images.prepare(messages)
    sent = messages[0]["content"][0]["image_url"]
    img = Image.open(io.BytesIO(base64.b64decode(sent.split(",", 1)[1])))
    assert img.size == target_size(4000, 3000, "high")


def test_remote_urls_are_left_alone():
    """Fetching them would make the central download any address a caller
    names, from inside the network it runs in."""
    messages = _messages("http://192.168.0.10/internal.png")
    assert images.prepare(messages)[0]["content"][1]["image_url"]["url"] == \
        "http://192.168.0.10/internal.png"
    assert not images.has_inline_images(messages)


def test_a_text_only_chat_is_not_touched():
    messages = [{"role": "user", "content": "hello"}]
    assert not images.has_inline_images(messages)
    assert images.prepare(messages) == [{"role": "user", "content": "hello"}]


# ---- refused from the header, before decoding ----

def _png_claiming(width, height):
    """A tiny PNG whose header claims a huge size, with pixel data that is
    garbage. If anything tried to decode it, the error would be "damaged",
    not "too large" -- so the message proves where it stopped."""
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(raw).decode()


def test_a_decompression_bomb_is_refused_from_its_header():
    """100 megapixels declared in a file of a few hundred bytes."""
    with pytest.raises(ImageError, match="too large to decode"):
        images.prepare(_messages(_png_claiming(10000, 10000)))


def test_a_bigger_bomb_is_refused_the_same_way():
    """Over twice Pillow's limit, Pillow itself raises on open; that has to
    become the same sentence, not a traceback."""
    with pytest.raises(ImageError, match="too large to decode"):
        images.prepare(_messages(_png_claiming(20000, 20000)))


def test_original_over_the_patch_limit_is_refused_before_decoding():
    with pytest.raises(ImageError, match="detail=high"):
        images.prepare(_messages(_png_claiming(6000, 6000), detail="original"))


def test_a_48_megapixel_photo_is_not_a_bomb():
    """The pixel ceiling must not catch a real high-end phone photo."""
    assert 8000 * 6000 <= images.MAX_PIXELS


def test_without_pillow_it_is_a_sentence_not_a_crash(monkeypatch):
    """An install that missed the new dependency serves text exactly as
    before and explains itself on the first image."""
    monkeypatch.setitem(sys.modules, "PIL", None)
    url = "data:image/png;base64," + base64.b64encode(b"x").decode()
    with pytest.raises(ImageError, match="sursumai update") as caught:
        images.prepare(_messages(url))
    assert caught.value.status == 503


# ---- through the central, to a model on a real socket ----

fastapi_testclient = pytest.importorskip("fastapi.testclient")
TestClient = fastapi_testclient.TestClient

from central import app as central_app  # noqa: E402
from central.db import DeployState, Store  # noqa: E402


def _recording_model():
    """A fake OpenAI server that keeps the last request body it was sent."""
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen["body"] = json.loads(body)
            reply = json.dumps({
                "id": "x", "object": "chat.completion", "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "a cat"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


@pytest.fixture
def wired(tmp_path, monkeypatch):
    store = Store(path=tmp_path / "img.db")
    monkeypatch.setattr(central_app, "store", store)
    monkeypatch.setattr(central_app, "_reconcile_stale", lambda *a, **kw: None)

    async def _noop(deploy_id):
        return None

    monkeypatch.setattr(central_app, "_deploy_job", _noop)
    server, seen = _recording_model()
    with TestClient(central_app.app) as client:
        token = client.post("/auth/register", json={
            "email": "img@x.com", "password": "hunter2hunter2"}).json()["token"]
        client.headers.update({"Authorization": f"Bearer {token}"})
        body = client.post("/deploys", json={"model": "org/vl", "runtime": "llama"}).json()
        deploy = store.get(body["id"])
        deploy.status = DeployState.HEALTHY
        deploy.endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1"
        store.update(deploy)
        yield client, body["id"], seen
    server.shutdown()
    server.server_close()


def _image_size_the_model_got(seen):
    part = next(p for p in seen["body"]["messages"][0]["content"]
                if p["type"] == "image_url")
    data = part["image_url"]["url"].split(",", 1)[1]
    return Image.open(io.BytesIO(base64.b64decode(data))).size


def test_the_model_receives_the_resized_photo_through_v1(wired):
    client, deploy_id, seen = wired
    url = _data_url(_photo(4000, 3000), "JPEG")
    resp = client.post("/v1/chat/completions", json={
        "model": deploy_id, "messages": _messages(url), "max_tokens": 8})
    assert resp.status_code == 200, resp.text
    assert _image_size_the_model_got(seen) == target_size(4000, 3000, "high")


def test_the_model_receives_the_resized_photo_through_the_playground(wired):
    client, deploy_id, seen = wired
    url = _data_url(_photo(4000, 3000), "JPEG")
    resp = client.post(f"/deploys/{deploy_id}/chat", json={
        "messages": _messages(url, detail="low"), "max_tokens": 8})
    assert resp.status_code == 200, resp.text
    assert _image_size_the_model_got(seen) == (512, 384)


def test_a_refused_image_never_reaches_the_model(wired):
    """And the SDK can read why: OpenAI's error shape under /v1."""
    client, deploy_id, seen = wired
    url = _data_url(_photo(32, 32), "BMP")
    resp = client.post("/v1/chat/completions", json={
        "model": deploy_id, "messages": _messages(url)})
    assert resp.status_code == 400
    error = resp.json()["error"]
    assert "BMP" in error["message"]
    assert error["type"] == "invalid_request_error"
    assert "body" not in seen, "the model was called with an image we refused"


def test_the_playground_reads_the_refusal_as_detail(wired):
    """web/app.js reads `detail` on every management call."""
    client, deploy_id, _ = wired
    resp = client.post(f"/deploys/{deploy_id}/chat", json={
        "messages": _messages(_png_claiming(10000, 10000))})
    assert resp.status_code == 400
    assert "too large to decode" in resp.json()["detail"]
