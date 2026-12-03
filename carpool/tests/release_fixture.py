"""Synthetic host files only; never inspect installed host services/configs."""
import json


def host_inventory(tmp_path, release):
    inventory = {}
    for name in sorted(release.HOST_ITEMS):
        path = (tmp_path / name).resolve()
        path.mkdir()
        (path / 'artifact').write_text('synthetic ' + name)
        version = path / 'VERSION'
        value = '150.0.1.2-1' if name == 'chrome' else '1.0.0'
        version.write_text(value)
        inventory[name] = dict(path=str(path), version_path=str(version), version=value,
                               version_kind='text', sha256=release._path_sha256(path))
        if name in ('chrome','novnc'):
            source = tmp_path / (name+'.synthetic-package')
            source.write_text('synthetic archive ' + name)
            inventory[name].update(source_path=str(source.resolve()),source_sha256=release._path_sha256(source))
        if name == 'chrome': inventory[name]['version_kind']='chrome_package'
    config = tmp_path / 'synthetic-private-config.json'
    config.write_text('{}')
    units = {}
    for name in ('runtime', 'relay'):
        unit = tmp_path / (name + '.service')
        unit.write_text('ExecStart=' + inventory[name]['path'] + '/run\n')
        units[name] = dict(path=str(unit.resolve()), sha256=release._path_sha256(unit))
    protocol = dict(version=1, compatible_schema=19,
                    artifact_paths={k: inventory[k]['path'] for k in release.HOST_ITEMS - {'config_protocol'}},
                    config_paths=[str(config.resolve())], units=units)
    path = tmp_path / 'config-schema.json'
    path.write_text(json.dumps(protocol))
    inventory['config_protocol']=dict(path=str(path.resolve()),version_path=str(path.resolve()),
        version='1',version_kind='json',sha256=release._path_sha256(path))
    return inventory
