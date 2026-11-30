"""Collect a fixed set of browser observations without page text, cookies or URLs."""
import json
import sys
from urllib.parse import urlsplit

from playwright.sync_api import Error, sync_playwright


WEBGL_SAMPLE = """() => {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 16;
  const gl = canvas.getContext('webgl', { antialias: false });
  if (!gl) return null;
  const start = performance.now();
  gl.clearColor(1, 0, 0, 1);
  gl.clear(gl.COLOR_BUFFER_BIT);
  const pixel = new Uint8Array(4);
  gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, pixel);
  return {
    width: gl.drawingBufferWidth,
    height: gl.drawingBufferHeight,
    framebufferReadMs: Math.round((performance.now() - start) * 100) / 100,
    pixelMatches: pixel[0] === 255 && pixel[1] === 0 && pixel[2] === 0 && pixel[3] === 255,
  };
}"""


def observe(target, heading, fixture):
    origin = urlsplit(target)
    if (origin.scheme not in ("http", "https") or origin.hostname != "127.0.0.1"
            or origin.username or origin.password or origin.query or origin.fragment):
        raise ValueError("Expected a loopback URL without credentials")

    def route_request(route):
        destination = urlsplit(route.request.url)
        if (destination.scheme, destination.netloc) != (origin.scheme, origin.netloc):
            return route.abort()
        if route.request.method not in ("GET", "HEAD"):
            return route.abort()
        try:
            response = route.fetch(timeout=4000, max_redirects=0)
        except Error:
            return route.abort()
        if 300 <= response.status < 400:
            return route.fulfill(status=response.status, body="Redirect blocked by the assessment boundary.")
        return route.fulfill(response=response)

    with sync_playwright() as driver:
        # Software rendering is enabled only for the bundled, network-isolated fixture.
        args = ["--enable-unsafe-swiftshader"] if fixture else []
        browser = driver.chromium.launch(headless=True, args=args)
        try:
            context = browser.new_context(service_workers="block", accept_downloads=False)
            context.route("**/*", route_request)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            response = page.goto(target, wait_until="domcontentloaded", timeout=6000)
            return {
                "status": response.status if response else None,
                "headingVisible": page.get_by_role("heading", name=heading, exact=True).first.is_visible(),
                "webgl": page.evaluate(WEBGL_SAMPLE),
            }
        finally:
            browser.close()


if __name__ == "__main__":
    config = json.load(sys.stdin)
    print(json.dumps(observe(config["target"], config["expectedHeading"], config["fixture"])))
