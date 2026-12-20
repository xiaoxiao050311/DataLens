"""HTTP assertions against a verified, independent native Windows BAT listener."""

import argparse
import time

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    if args.port == 8010 or not 1024 <= args.port <= 65535:
        parser.error("The probe must use an independent temporary port, not 8010.")
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=20
    ) as client:
        deadline = time.monotonic() + 60
        last_error = None
        while time.monotonic() < deadline:
            try:
                response = client.get("/", timeout=2)
                if response.status_code == 200:
                    break
                last_error = f"HTTP {response.status_code}"
            except httpx.TransportError as exc:
                last_error = str(exc)
            time.sleep(0.5)
        else:
            raise AssertionError(f"Windows launcher was not ready: {last_error}")

        for path in ("/", "/sources", "/settings", "/evaluation", "/static/styles/shell.css", "/static/icons/sprite.svg", "/static/icons/datalens-logo.svg"):
            response = client.get(path)
            assert response.status_code == 200, (path, response.status_code)

        assert client.get("/api/sources").raise_for_status().json() == []
        settings = client.get("/api/model-settings").raise_for_status().json()
        assert settings["has_api_key"] is False
        catalog = client.get("/api/model-catalog").raise_for_status().json()
        assert catalog["providers"] == []

        response = client.post(
            "/api/sources/import",
            params={"filename": "windows-smoke.csv"},
            content=b"group,value\nA,1\nB,2\n",
            headers={"Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 201, response.text
        source_id = response.json()["id"]
        assert source_id
        source_path = f"/api/sources/{source_id}"
        profile = client.get(f"{source_path}/profile").raise_for_status().json()
        assert len(profile["tables"]) == 1
        assert profile["tables"][0]["row_count"] == 2

        # The current API must reject deletion without explicit confirmation.
        denied = client.request("DELETE", source_path, json={"confirmed": False})
        assert denied.status_code == 400, denied.text
        assert len(client.get("/api/sources").raise_for_status().json()) == 1
        deleted = client.request("DELETE", source_path, json={"confirmed": True})
        assert deleted.raise_for_status().json()["deleted"] is True
        assert client.get("/api/sources").raise_for_status().json() == []

    print("Windows BAT launcher, pages, empty data, model boundary, CSV profile and confirmed deletion passed.")


if __name__ == "__main__":
    main()
