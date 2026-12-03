import json

import pytest
from carpool.db import Db
from carpool.public_environment import initialize
from carpool.public_worker import check_config


def test_worker_requires_private_config_and_matching_public_database(tmp_path):
    root = tmp_path / 'public'
    path = initialize(root, 'https://public.test', 'https://mirror.test')
    db = Db(path)
    db.migrate()
    db.close()
    config = tmp_path / 'worker.json'
    config.write_text(json.dumps({'db':str(path)}))
    config.chmod(0o600)
    assert check_config(config, root) == path
    config.chmod(0o644)
    with pytest.raises(ValueError):
        check_config(config, root)
    config.chmod(0o600)
    alias = tmp_path / 'alias'
    alias.symlink_to(config)
    with pytest.raises(ValueError):
        check_config(alias, root)
    config.write_text(json.dumps({'db':str(tmp_path / 'commercial.db')}))
    with pytest.raises(ValueError):
        check_config(config, root)
