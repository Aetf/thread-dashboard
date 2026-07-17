"""Dev helper: screenshot the dashboard in light/dark for visual review."""

import asyncio
import sys

from playwright.async_api import async_playwright


async def main(base: str) -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        for scheme in ("light", "dark"):
            page = await browser.new_page(
                viewport={"width": 1500, "height": 950}, color_scheme=scheme
            )
            await page.goto(base)
            await page.wait_for_timeout(6000)  # let ws + force layout settle
            await page.screenshot(path=f"/tmp/td-{scheme}.png")
            errors = await page.evaluate("window.__errors || []")
            print(scheme, "console errors:", errors)
            await page.close()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8480"))
