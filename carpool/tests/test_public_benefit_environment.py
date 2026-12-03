"""PB16: fail closed before automatic migration of an unintended database."""
import pytest


def test_public_environment_requires_explicit_empty_root_and_exact_identity(tmp_path):
    from carpool.public_environment import initialize, validate
    root = tmp_path / 'public'
    db = initialize(root, 'https://public.test', 'https://mirror.test')
    assert validate(root, db, 'https://public.test', 'https://mirror.test') == db
    assert initialize(root, 'https://public.test', 'https://mirror.test') == db
    with pytest.raises(ValueError):
        validate(root, tmp_path / 'commercial.sqlite', 'https://public.test', 'https://mirror.test')
    with pytest.raises(ValueError):
        validate(root, db, 'https://commercial.test', 'https://mirror.test')
    occupied = tmp_path / 'occupied'
    occupied.mkdir()
    (occupied / 'commercial.sqlite').write_bytes(b'untouched')
    with pytest.raises(ValueError):
        initialize(occupied, 'https://public.test', 'https://mirror.test')
    assert (occupied / 'commercial.sqlite').read_bytes() == b'untouched'
    for origin in ('http://public.test', 'https://user:pass@public.test', 'https://public.test/path'):
        with pytest.raises(ValueError):
            initialize(tmp_path / 'invalid', origin, 'https://mirror.test')
