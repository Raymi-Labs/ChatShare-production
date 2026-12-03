import pytest
from mirror_control import slot_observability as observation


@pytest.mark.parametrize("existing", [None, 2, 100])
def test_sequence_fences_imported_snapshots(db, existing):
    def check(c):
        c.execute("DELETE FROM slot_observation_sequence")
        c.execute("INSERT INTO slot_snapshots(slot_id,vm_id,observation_generation) VALUES ('imported','imported',41)")
        if existing is not None:
            c.execute("INSERT INTO slot_observation_sequence(id,generation) VALUES (1,?)", (existing,))
        expected = max(existing or 0, 41) + 1
        assert observation.begin_on(c, 'all') == expected
        assert observation.begin_on(c, 'imported') == expected + 1
        with pytest.raises(ValueError, match='observation_superseded'):
            observation.guard_on(c, slot='imported', generation=41)
    db.write_now(check)
