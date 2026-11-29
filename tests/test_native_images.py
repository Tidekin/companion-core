"""Images attached in the native client are signed by hash and reach the chat model."""

import base64
import io
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PIL import Image

from companion import owner_authority, paid_budget
from companion.owner_authority_protocol import OwnerGrantPolicy, OwnerRuntimeConfig
from companion.store import after
from tests.conftest import run
from tests.support.live_image_input import image_parts, options
from tests.support.native_chat import enroll, packet
from tests.support.owner_authority import activate
from tests.support.owner_console import client as client
from tests.support.paid_model import approved_live


def photo(color="blue", size=(8, 6), fmt="PNG"):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format=fmt)
    return out.getvalue()


def authorize(core, tmp_path, **image_limits):
    scope = options()
    if image_limits:
        image = scope["paid_options"]["image_input"]
        scope["paid_options"]["image_input"] = image.model_copy(update=image_limits)
    for name, value in scope["core_options"].items():
        setattr(core.settings, name, value)
    approved_live(core, tmp_path, **scope["paid_options"])
    core.settings.owner_runtime = OwnerRuntimeConfig(mode="ENABLED")
    core.settings.rich_input_scope = "references_v1"
    key = Ed25519PrivateKey.generate()
    policy = OwnerGrantPolicy(owner_qq_id=core.settings.owner_qq_id,
        purposes=["chat", "content", "history", "image"], authorization_sha256="d" * 64,
        paid_contract_sha256=paid_budget.sha(paid_budget.snapshot(core.settings)),
        capability_policies={"image": owner_authority.capability_hashes(core.settings)["image"]},
        history={"scope": "owner_private", "not_before": after(core.clock(), -3600),
                 "max_turns": 16, "max_utf8_bytes": 64000},
        capture={"public_key": key.public_key().public_bytes_raw().hex(),
                 "identity_sha256": paid_budget.sha([core.settings.owner_qq_id,
                                                     core.settings.bot_qq_id]),
                 "protocol_epoch": "native-image-test"})
    activate(core, policy)


def test_signed_multi_image_message_through_nginx(client, core, tmp_path):
    import os
    import random

    import httpx

    from companion.console_api import COOKIE
    from tests.console_proxy import console_proxy

    if os.environ.get("COMPANION_TEST_CONSOLE_PROXY") != "1":
        pytest.skip("Requires the shipped native Nginx proxy")
    authorize(core, tmp_path, max_images_per_request=2, max_bytes_per_image=1_000_000,
              max_pixels_per_image=450 * 450)
    key = Ed25519PrivateKey.generate()
    headers, authority = enroll(client, key)
    photos = []
    for seed in (1, 2):
        stream = io.BytesIO()
        pixels = random.Random(seed).randbytes(450 * 450 * 3)
        Image.frombytes("RGB", (450, 450), pixels).save(stream, "PNG")
        photos.append(("image/png", stream.getvalue()))
    assert sum(len(data) for _, data in photos) > 1024 * 1024
    body = packet(core, key, authority, images=photos)
    del body["images"]

    async def scenario():
        async with console_proxy(core, tmp_path) as proxy, httpx.AsyncClient(
            base_url=proxy.url, verify=proxy.verify, trust_env=False,
        ) as http:
            http.cookies.set(COOKIE, client.cookies.get(COOKIE))
            sent = await http.post("/v1/console/chat/messages",
                headers={**headers, "Origin": proxy.url}, data={"message": json.dumps(body)},
                files=[("images", ("photo.png", data, mime)) for mime, data in photos])
            assert sent.status_code == 202, sent.text

    run(scenario())


@pytest.mark.parametrize("multipart", [False, True])
def test_a_native_image_reaches_the_model_and_its_preview_follows_the_message(
    client, core, tmp_path, multipart, monkeypatch,
):
    from companion import native_images
    from tests.sdk_reader_fixture import answer, response, worker_for

    save_preview = native_images.save_preview

    def save_in_transaction(store, *args):
        assert store.in_write_transaction
        return save_preview(store, *args)

    monkeypatch.setattr(native_images, "save_preview", save_in_transaction)
    authorize(core, tmp_path)
    key = Ed25519PrivateKey.generate()
    headers, authority = enroll(client, key)
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        return response(answer('这只猫好圆。'), stream=requests[-1].get('stream'))

    original = photo()

    async def scenario():
        async with worker_for(core, provider) as worker:
            signed = packet(core, key, authority, '你看', images=[('image/png', original)])
            endpoint = '/v1/console/chat/messages'
            if multipart:
                del signed['images']
                fields = {'message': json.dumps(signed)}
                files = {'images': ('photo.png', original, 'image/png')}
                denied = client.post(endpoint, data=fields, files=files,
                                     headers={**headers, 'X-CSRF-Token': 'wrong'})
                assert denied.status_code == 403
                swapped = client.post(endpoint, data=fields, headers=headers,
                    files={'images': ('photo.png', photo('red'), 'image/png')})
                assert swapped.status_code == 403
                assert swapped.json()["error"] == "NATIVE_INPUT_CHANGED"
                sent = client.post(endpoint, data=fields, headers=headers, files=files)
            else:
                sent = client.post(endpoint, headers=headers, json=signed)
            assert sent.status_code == 202, sent.text
            event_id, job_id = sent.json()['event_id'], sent.json()['job_id']
            assert await worker.run_once('native-image', job_id=job_id)
            assert image_parts(requests[-1]), 'the model saw no image'
            turn = client.get('/v1/console/chat/messages/' + event_id).json()['items'][0]
            assert turn['images'] == [{'slot': 0}]
            assert turn['replies'][0]['text'] == '这只猫好圆。'
            preview = client.get(f'/v1/console/chat/messages/{event_id}/images/0',
                                 headers=headers)
            assert preview.status_code == 200
            assert preview.headers['content-type'] == 'image/jpeg'
            with Image.open(io.BytesIO(preview.content)) as image:
                assert image.size == (8, 6) and not image.info.get('exif')
            assert client.get(f'/v1/console/chat/messages/{event_id}/images/1',
                              headers=headers).status_code == 404
            return event_id

    event_id = run(scenario())
    from companion.content import erase_content

    (native_images.directory(core.store) / (event_id + ".0.jpg.tmp")).write_bytes(b"partial")
    erase_content(core.store, [event_id])
    assert not list(native_images.directory(core.store).glob(event_id + '.*'))


def test_image_bytes_must_match_the_signed_hash_and_type(client, core, tmp_path):
    authorize(core, tmp_path)
    key = Ed25519PrivateKey.generate()
    headers, authority = enroll(client, key)
    signed = packet(core, key, authority, '你看', images=[('image/png', photo())])
    swapped = {**signed, 'images': [{'mime_type': 'image/png', 'data_base64':
                                     base64.b64encode(photo('red')).decode()}]}
    result = client.post('/v1/console/chat/messages', headers=headers, json=swapped)
    assert result.status_code == 403 and 'NATIVE_INPUT_CHANGED' in result.text
    lying = packet(core, key, authority, '你看', images=[('image/png', photo(fmt='JPEG'))])
    result = client.post('/v1/console/chat/messages', headers=headers, json=lying)
    assert result.status_code == 400 and 'NATIVE_IMAGE_INVALID' in result.text
    unsigned = {**packet(core, key, authority, '你看'),
                'images': signed['images']}
    result = client.post('/v1/console/chat/messages', headers=headers, json=unsigned)
    assert result.status_code == 403
    image_only = packet(core, key, authority, '', images=[('image/png', photo())])
    assert client.post('/v1/console/chat/messages', headers=headers,
                       json=image_only).status_code == 202
