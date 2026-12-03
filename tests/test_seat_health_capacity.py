"""Allocation and presale capacity exclude transiently unavailable accounts."""
import pytest
from test_memory_fixture_support import prepared_memory_off
from utils import configs, seed_lifecycle, store
from utils.antiban import circuit, cooldown

NOW = 1_800_000_000

@pytest.mark.parametrize('state', ['OPEN', 'HALF_OPEN', 'cooling'])
def test_capacity_and_allocation_share_transient_health(db, monkeypatch, state):
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 2)
    monkeypatch.setattr(configs, 'enable_antiban', False)
    for token in ('limited', 'available'):
        store.upsert_account(token, plan_type='plus', status='healthy')
        prepared_memory_off(token, now=NOW)
    monkeypatch.setattr(circuit, 'circuit_state', lambda token:
                        circuit.CircuitState[state] if token == 'limited' and state != 'cooling'
                        else circuit.CircuitState.CLOSED)
    monkeypatch.setattr(cooldown, 'get_next_available', lambda token:
                        NOW + 60 if token == 'limited' and state == 'cooling' else 0)
    cap = seed_lifecycle.capacity_check('plus', 'shared', now=NOW)
    assert cap['healthy'] == 1
    assert cap['capacity'] == 2
    assert seed_lifecycle.snapshot_seat_occupancy(now=NOW)['accounts']['healthy'] == 1
    store.create_user_with_trial('health-seat@example.test', password_hash='synthetic',
                                 seed='health-seat', status='active', trial_tier='plus', trial_total=0)
    store.create_order('health-order', 'health-seat@example.test', 'plus-shared-1m', '1')
    store.activate_order('health-order', NOW + 86400)
    assert seed_lifecycle.route_seed('health-seat', 2, now=NOW) == 'available'
