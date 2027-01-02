"""Single-part upload authorization can recover once from a peer reset."""
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
import requests
from urllib3.exceptions import ProtocolError

from tator.util._upload_file import _upload_file


def reset():
    return requests.exceptions.ConnectionError(
        ProtocolError("Connection aborted.", ConnectionResetError(104, "Connection reset by peer"))
    )


def make_api():
    api = Mock()
    api.session = Mock(spec=requests.Session)
    return api


def test_single_part_authorization_reset_retries_once_and_uploads_once(tmp_path):
    path = tmp_path / "sample.mp4"
    payload = b"original video"
    path.write_bytes(payload)
    api = make_api()
    info = SimpleNamespace(urls=["https://example.invalid/unused"], key="managed/object", upload_id="")

    def authorize(*args, **kwargs):
        if api.get_upload_info.call_count == 1:
            raise reset()
        api.session.close.assert_called_once_with()
        return info

    api.get_upload_info.side_effect = authorize
    with patch("tator.util._upload_file.requests.put", return_value=Mock(status_code=200)) as put:
        results = list(_upload_file(api, 7, str(path), media_id=20, filename="sample.mp4", bucket_id=9))
    expected = call(7, num_parts=1, media_id=20, filename="sample.mp4", bucket_id=9)
    assert api.get_upload_info.call_args_list == [expected, expected]
    put.assert_called_once_with(info.urls[0], data=payload, timeout=30, headers={})
    api.complete_upload.assert_not_called()
    assert results == [(100, info)]


def test_second_reset_is_not_retried(tmp_path):
    path = tmp_path / "sample"
    path.write_bytes(b"data")
    api = make_api()
    api.get_upload_info.side_effect = [reset(), reset()]
    with patch("tator.util._upload_file.requests.put") as put, pytest.raises(requests.exceptions.ConnectionError):
        list(_upload_file(api, 7, str(path)))
    assert api.get_upload_info.call_count == 2
    api.session.close.assert_called_once_with()
    put.assert_not_called()


def test_multipart_authorization_is_not_retried(tmp_path):
    path = tmp_path / "sample"
    path.write_bytes(b"two parts")
    api = make_api()
    api.get_upload_info.side_effect = reset()
    with patch("tator.util._upload_file.requests.put") as put, pytest.raises(requests.exceptions.ConnectionError):
        list(_upload_file(api, 7, str(path), chunk_size=5))
    api.get_upload_info.assert_called_once_with(7, num_parts=2)
    api.session.close.assert_not_called()
    put.assert_not_called()


@pytest.mark.parametrize("error", [
    requests.exceptions.ConnectionError("DNS lookup failed"),
    requests.exceptions.SSLError("bad certificate"),
    requests.exceptions.HTTPError("401"),
])
def test_unrelated_authorization_errors_are_not_retried(tmp_path, error):
    path = tmp_path / "sample"
    path.write_bytes(b"data")
    api = make_api()
    api.get_upload_info.side_effect = error
    with patch("tator.util._upload_file.requests.put") as put, pytest.raises(type(error)):
        list(_upload_file(api, 7, str(path)))
    api.get_upload_info.assert_called_once_with(7, num_parts=1)
    api.session.close.assert_not_called()
    put.assert_not_called()


def test_reset_during_put_does_not_restart_authorization(tmp_path):
    path = tmp_path / "sample"
    path.write_bytes(b"data")
    api = make_api()
    api.get_upload_info.return_value = SimpleNamespace(urls=["https://example.invalid/object"], key="managed/object", upload_id="")
    with patch("tator.util._upload_file.requests.put", side_effect=reset()) as put, pytest.raises(requests.exceptions.ConnectionError):
        list(_upload_file(api, 7, str(path)))
    api.get_upload_info.assert_called_once_with(7, num_parts=1)
    api.session.close.assert_not_called()
    put.assert_called_once()
