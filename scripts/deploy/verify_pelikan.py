"""Read-only release check: exact font bytes and client TTL at both edges, private origin."""
import argparse
import hashlib
import json
import os
import tempfile
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


BUCKET = "quill-cloud-proxy-licensed-webfonts"
ORIGIN = f"https://storage.googleapis.com/{BUCKET}"
CLIENT = build_opener(NoRedirect)


def has_one_year_public_cache(headers: Message) -> bool:
    # FORCE_CACHE_ALL rewrites Cache-Control to public and max-age. Accept
    # exactly that edge form or the original immutable form, including when
    # directives span multiple fields. Reject duplicates and contradictions.
    # https://cloud.google.com/cdn/docs/using-ttl-overrides
    directives = sorted(
        part.strip().lower()
        for field in headers.get_all("Cache-Control", [])
        for part in field.split(",")
    )
    return directives in (
        ["max-age=31536000", "public"],
        ["immutable", "max-age=31536000", "public"],
    )


def denied(url):
    try:
        with CLIENT.open(url, timeout=15) as response:
            raise RuntimeError(f"unexpected direct access ({response.status}): {url}")
    except HTTPError as error:
        if error.code not in (401, 403):
            raise
        error.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--stage-nyte-preview", metavar="TEMP_BUILD", type=Path,
                       help="stage verified CDN objects in the ephemeral NYTE browser-test build")
    stage.add_argument("--stage-tr-preview", action="store_true",
                       help="stage verified CDN objects only in a hosted browser-test checkout")
    args = parser.parse_args()
    manifest = json.loads((Path(__file__).resolve().parents[2] / "infra/pelikan-v1.json").read_text())
    if len(manifest) != 8:
        raise ValueError("expected eight font objects")
    preview = None
    hosts = ("nytokenexchange.com", "nytex.com", "trustedrouter.com")
    if args.stage_nyte_preview:
        root = args.stage_nyte_preview.resolve(strict=True)
        if Path(tempfile.gettempdir()).resolve() not in root.parents or not (root / "new-york/index.html").is_file():
            raise ValueError("expected a generated NYTE site in a temporary directory")
        preview = root / "static/fonts/pelikan-v1"
        hosts = ("nytokenexchange.com",)
    elif args.stage_tr_preview:
        root = Path(__file__).resolve().parents[2]
        if (os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"
                or Path(os.environ["GITHUB_WORKSPACE"]).resolve() != root
                or os.getenv("GITHUB_JOB") not in {"browser", "browser-post-cutover"}):
            raise ValueError("expected a disposable hosted browser-test checkout")
        preview = root / "src/trusted_router/static/fonts/pelikan-v1"
        hosts = ("trustedrouter.com",)
    if preview is not None:
        if preview.resolve() != preview:
            raise ValueError("preview path contains a symlink")
        preview.mkdir(parents=True)
    else:
        denied(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o?maxResults=1")
    for name, expected in manifest.items():
        path = f"/static/fonts/pelikan-v1/{name}"
        for host in hosts:
            with CLIENT.open(f"https://{host}{path}", timeout=15) as response:
                data = response.read(2_000_001)
                if (response.status != 200 or response.headers.get_content_type() != "font/woff2"
                        or len(data) > 2_000_000 or data[:4] != b"wOF2"
                        or hashlib.sha256(data).hexdigest() != expected
                        or not has_one_year_public_cache(response.headers)):
                    cache = response.headers.get_all("Cache-Control", [])
                    raise RuntimeError(f"font acceptance failed: {host}{path}; status={response.status}, cache={cache}")
        if preview:
            with (preview / name).open("xb") as staged:
                staged.write(data)
            continue
        denied(ORIGIN + path)
        print(f"{name}: both edges 200, SHA-256 matched, public one-year cache; anonymous origin denied")


if __name__ == "__main__":
    main()
