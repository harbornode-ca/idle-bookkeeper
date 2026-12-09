from fastapi.testclient import TestClient

from ibk import __version__
from ibk.app import create_app
from ibk.config import Config


def make_config(tmp_path):
    return Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")


def test_startup_creates_directories_and_database(tmp_path):
    config = make_config(tmp_path)

    with TestClient(create_app(config)):
        pass

    assert config.database_path.is_file()
    assert config.upload_dir.is_dir()


def test_health_endpoint_reports_version(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_home_page_renders(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert "Idle Bookkeeper" in response.text
    assert __version__ in response.text


def test_unknown_page_renders_error_template(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        response = client.get("/does-not-exist")

    assert response.status_code == 404
    assert "Page not found." in response.text
