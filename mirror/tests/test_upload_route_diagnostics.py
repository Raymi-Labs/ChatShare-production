from mirror.observability import route_template


def test_upload_stage_names_survive_without_resource_ids_or_query():
    assert route_template('/backend-api/files/upload_reservations/file-private/claim_and_finish?token=secret') == '/backend-api/files/upload_reservations/{segment}/claim_and_finish'
    assert route_template('/backend-api/files/file-private/image_safety_preview') == '/backend-api/files/{segment}/image_safety_preview'
    assert route_template('/backend-api/files/process_upload_stream') == '/backend-api/files/process_upload_stream'
    assert route_template('/__upload/blob.oaiusercontent.com/private.pdf?sig=secret') == '/__upload/{segment}/{segment}'
    # File/library route words stay readable in a denial log; only the resource
    # id under them is replaced.
    assert route_template('/backend-api/files/library/files/libfile_private/download_redirect') == '/backend-api/files/library/files/{segment}/download_redirect'
    assert route_template('/backend-api/conversation/c_private/interpreter/download') == '/backend-api/conversation/{segment}/interpreter/download'
    assert route_template('/backend-api/estuary/content?id=file_private') == '/backend-api/estuary/content'
