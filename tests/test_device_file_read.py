from types import SimpleNamespace

import pytest

from device_file_read import file_read_failure

PATH = '/data/user/0/com.demo/databases/tradplus.db-wal'


@pytest.mark.parametrize('stream', ['stdout', 'stderr'])
@pytest.mark.parametrize('code', [0, 1])
def test_exact_path_missing_is_recognized_in_either_stream(stream, code):
    response = SimpleNamespace(returncode=code, stdout=b'', stderr=b'')
    setattr(response, stream, ('head: '+PATH+': No such file or directory\n').encode())
    assert file_read_failure(response, PATH) == 'missing'


@pytest.mark.parametrize('text', [
    'head: '+PATH+': Permission denied', 'run-as: package not debuggable: com.demo',
    "su: invalid uid/gid '-c'", '/system/bin/sh: head: not found',
    'head: /data/user/0/com.other/tradplus.db-wal: No such file or directory'])
def test_zero_exit_command_error_does_not_count_as_missing_or_file_data(text):
    assert file_read_failure(SimpleNamespace(returncode=0, stdout=text), PATH) == 'unreadable'


def test_permission_error_outranks_conflicting_missing_message():
    response = SimpleNamespace(returncode=0,
        stdout='head: '+PATH+': No such file or directory', stderr='head: '+PATH+': Permission denied')
    assert file_read_failure(response, PATH) == 'unreadable'


def test_bare_permission_error_cannot_be_treated_as_absent_sidecar():
    response = SimpleNamespace(returncode=1,
        stdout='head: '+PATH+': No such file or directory', stderr='Permission denied')
    assert file_read_failure(response, PATH) == 'unreadable'


@pytest.mark.parametrize('raw', [b'', b'\x37\x7f\x06\x82data', b'SQLite format 3\0binary', b'<map/>'])
def test_file_contents_are_left_to_their_parser(raw):
    assert file_read_failure(SimpleNamespace(returncode=0, stdout=raw), PATH) == ''
