"""PB05: upload ownership must obey the same binding fence as conversations."""
from mirror.seats import SeatBook


def test_reused_seat_cannot_read_previous_upload_or_accept_late_claim(tmp_path):
    path = str(tmp_path / 'ledger.json')
    book = SeatBook(path)
    book.bind('seat-1', 'b-1')
    old = book.scoped('seat-1', 'b-1')
    assert old.claim('upload:private', 'seat-1')
    book.bind('seat-1', 'b-2')
    fresh = book.scoped('seat-1', 'b-2')
    assert not fresh.owns('upload:private', 'seat-1')
    assert not old.claim('upload:late', 'seat-1')
    restarted = SeatBook(path)
    assert not restarted.scoped('seat-1', 'b-2').owns('upload:private', 'seat-1')


def test_unscoped_legacy_upload_not_proof_of_current_owner(tmp_path):
    book = SeatBook(str(tmp_path / 'ledger.json'))
    book.claim('upload:legacy', 'seat-1')
    book.bind('seat-1', 'b-9')
    assert not book.scoped('seat-1', 'b-9').owns('upload:legacy', 'seat-1')
