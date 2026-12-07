from pathlib import Path
from fastapi.responses import FileResponse

ASSETS = Path(__file__).resolve().parent / "dashboard"
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


def mount_dashboard(app):
    @app.get("/dashboard", include_in_schema=False)
    def dashboard():
        return FileResponse(ASSETS / "index.html", media_type="text/html", headers=HEADERS)

    @app.get("/dashboard/app.js", include_in_schema=False)
    def script():
        return FileResponse(ASSETS / "app.js", media_type="application/javascript", headers=HEADERS)

    @app.get("/dashboard/style.css", include_in_schema=False)
    def style():
        return FileResponse(ASSETS / "style.css", media_type="text/css", headers=HEADERS)
