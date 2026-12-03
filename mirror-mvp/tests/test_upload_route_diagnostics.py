from mirror.observability import route_template


def test_upload_stage_names_survive_without_resource_ids_or_query():
    assert route_template('/backend-api/files/upload_reservations/file-private/claim_and_finish?token=secret') == '/backend-api/files/upload_reservations/{segment}/claim_and_finish'
    assert route_template('/backend-api/files/file-private/image_safety_preview') == '/backend-api/files/{segment}/image_safety_preview'
    assert route_template('/backend-api/files/process_upload_stream') == '/backend-api/files/process_upload_stream'
    assert route_template('/__upload/blob.oaiusercontent.com/private.pdf?sig=secret') == '/__upload/{segment}/{segment}'
