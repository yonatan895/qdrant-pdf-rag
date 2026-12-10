from tests.devtools import replay, selection


def test_modules_import():
    assert selection.__doc__ and replay.__doc__
