# ruff: noqa: S101
import collections.abc
import importlib
import inspect
import json
import pathlib
import subprocess
import sys
import types
import typing
import uuid
from http import HTTPStatus

import pydantic
import pytest
import yaml
from core.api.api_request import KibaApiRequest
from core.api.middleware.origin_ip_middleware import OriginIpMiddleware
from core.api.openapi import OpenApiSchemaGenerator
from core.api.openapi import OpenApiTag
from core.api.route_metadata import RouteMetadata
from core.exceptions import BadRequestException
from core.exceptions import FoundRedirectException
from core.exceptions import TooManyRequestsException
from core.util.typing_util import UNDEFINED
from starlette.applications import Starlette
from starlette.routing import BaseRoute
from starlette.schemas import EndpointInfo
from starlette.testclient import TestClient

from geniespec.cli import build
from geniespec.cli import watch
from geniespec.genie import Renderer
from geniespec.genie import SemanticValidationException
from geniespec.genie import SyntacticValidationException
from geniespec.languages import PythonLanguageDefinition
from geniespec.types import KibaApi
from tests.spec import BASE_SPEC
from tests.spec import write_spec

PACKAGE_NAME = 'genie_test_api'


def _render(specYaml: str, outputDirectory: pathlib.Path) -> list[pathlib.Path]:
    return build(specPath=write_spec(specYaml=specYaml, directory=outputDirectory), target='python-server', outputDirectoryPath=outputDirectory / 'out')


def _generate(specYaml: str, outputDirectory: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _render(specYaml=specYaml, outputDirectory=outputDirectory)
    monkeypatch.syspath_prepend(str(outputDirectory / 'out'))
    for moduleName in [name for name in sys.modules if name.split('.')[0] == PACKAGE_NAME]:
        monkeypatch.delitem(sys.modules, moduleName)


def _module(name: str) -> types.ModuleType:
    return importlib.import_module(f'{PACKAGE_NAME}.v1.{name}')


class _AuthResolver:
    def __init__(self) -> None:
        self.policies: list[str] = []

    async def authorize_route(self, *, auth: str, request: KibaApiRequest[pydantic.BaseModel]) -> None:  # noqa: ARG002
        self.policies.append(auth)

    def get_route_security_schemes(self, *, auth: str) -> list[str]:  # noqa: ARG002
        return []


def _routes(calls: dict[str, dict[str, object]], returnValues: dict[str, object], authResolver: _AuthResolver | None = None, rateLimitExemptionResolver: object | None = None) -> list[BaseRoute]:
    internalClass = _module('internal').GenieTestApiV1Internal

    def implementation(methodName: str) -> object:
        if not inspect.iscoroutinefunction(getattr(internalClass, methodName)):

            async def stream(_self: object, **kwargs: object) -> collections.abc.AsyncIterator[object]:
                calls[methodName] = kwargs
                for item in typing.cast(list[object], returnValues.get(methodName, [])):
                    yield item

            return stream

        async def method(_self: object, **kwargs: object) -> object:
            calls[methodName] = kwargs
            return returnValues.get(methodName)

        return method

    internal = type('FakeInternal', (internalClass,), {name: implementation(methodName=name) for name in internalClass.__abstractmethods__})()
    extraArguments = {'rateLimitExemptionResolver': rateLimitExemptionResolver} if rateLimitExemptionResolver is not None else {}
    return typing.cast(list[BaseRoute], _module('api').create_routes(internal=internal, authResolver=authResolver or _AuthResolver(), **extraArguments))


def _client(calls: dict[str, dict[str, object]], returnValues: dict[str, object], authResolver: _AuthResolver | None = None) -> TestClient:
    return TestClient(Starlette(routes=_routes(calls=calls, returnValues=returnValues, authResolver=authResolver)))


def test_static_path_segments_match_before_path_parameters(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Note
    collectionName: Notes
    parentResource: Person
    attributes:
      - name: person-note-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
  - singleName: Person
    collectionName: People
    attributes:
      - name: person-id
        type: String
        isPrimary: true
      - name: email
        type: String
        isUnique: true
    transitions:
      - action: GET
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'get_person_by_email_v1': _module('resources').PersonV1(personId='p1', email='notes')})
    response = client.get('/people/email/notes')
    assert response.json() == {'person': {'personId': 'p1', 'email': 'notes'}}
    assert calls == {'get_person_by_email_v1': {'email': 'notes'}}


def test_string_defaults_fill_omitted_fields(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
transitions:
  - action: SEARCH
    requestFields:
      - name: sort
        type: String
        defaultValue: recent
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={})
    client.post('/search', json={})
    defaultSort = calls['search_v1']['sort']
    client.post('/search', json={'sort': 'oldest'})
    assert (defaultSort, calls['search_v1']['sort']) == ('recent', 'oldest')


def test_constraints_reject_values_outside_them(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Chain
    collectionName: Chains
    attributes:
      - name: chain-id
        type: Integer
        isPrimary: true
        minValue: 1
        maxValue: 2147483647
    transitions:
      - action: GET
  - singleName: Detail
    collectionName: Details
    attributes:
      - name: label
        type: String
        maxLength: 3
transitions:
  - action: SEARCH
    requestFields:
      - name: limit
        type: Integer
        minValue: 1
        maxValue: 100
      - name: preset
        type: String
        pattern: '^[a-z]+$'
      - name: tags
        type: List
        listValueTypes:
          - String
        minLength: 1
        maxLength: 2
      - name: details
        type: List
        listValueTypes:
          - Detail
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'get_chain_v1': _module('resources').ChainV1(chainId=8453)})
    client.post('/search', json={})
    assert calls == {'search_v1': {'limit': None, 'preset': None, 'tags': None, 'details': None}}
    client.post('/search', json={'limit': 100, 'preset': 'abc', 'tags': ['a', 'b'], 'details': [{'label': 'abc'}]})
    client.get('/chains/8453')
    assert calls == {'search_v1': {'limit': 100, 'preset': 'abc', 'tags': ['a', 'b'], 'details': [_module('resources').DetailV1(label='abc')]}, 'get_chain_v1': {'chainId': 8453}}
    invalidBodies = [{'limit': 0}, {'limit': 101}, {'preset': 'Abc'}, {'tags': []}, {'tags': ['a', 'b', 'c']}, {'details': [{'label': 'abcd'}]}]
    for body in invalidBodies:
        with pytest.raises(BadRequestException):
            client.post('/search', json=body)
    for chainId in (0, 2147483648):
        with pytest.raises(BadRequestException):
            client.get(f'/chains/{chainId}')


def test_mapping_types_work_in_parameters_requests_and_responses(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Survey
    collectionName: Surveys
    attributes:
      - name: survey-id
        type: String
        isPrimary: true
      - name: answers
        type: Mapping
        mappingKeyType: String
        mappingValueTypes:
          - Integer
        isSettable: true
    transitions:
      - action: CREATE
transitions:
  - action: SCORE
    requestFields:
      - name: weights
        type: Mapping
        mappingKeyType: String
        mappingValueTypes:
          - Float
        isRequired: true
    responseField:
      name: scores
      type: Mapping
      mappingKeyType: String
      mappingValueTypes:
        - Float
        - 'Null'
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    survey = _module('resources').SurveyV1(surveyId='s1', answers={'q1': 3})
    client = _client(calls=calls, returnValues={'create_survey_v1': survey, 'score_v1': {'q1': 1.5, 'q2': None}})
    surveyResponse = client.post('/surveys', json={'answers': {'q1': 3}})
    scoreResponse = client.post('/score', json={'weights': {'q1': 0.5}})
    assert calls == {'create_survey_v1': {'answers': {'q1': 3}}, 'score_v1': {'weights': {'q1': 0.5}}}
    assert surveyResponse.json() == {'survey': {'surveyId': 's1', 'answers': {'q1': 3}}}
    assert scoreResponse.json() == {'scores': {'q1': 1.5, 'q2': None}}


def test_json_values_round_trip_in_resources_requests_responses_and_exceptions(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Event
    collectionName: Events
    attributes:
      - name: event-id
        type: String
        isPrimary: true
      - name: payload
        type: Json
        isSettable: true
      - name: details
        type: Mapping
        isNullable: true
        mappingKeyType: String
        mappingValueTypes:
          - Json
      - name: items
        type: List
        listValueTypes:
          - Json
    transitions:
      - action: CREATE
exceptions:
  - name: EventRejectedException
    statusCode: 400
    fields:
      - name: payload
        type: Json
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    resources = _module('resources')
    payload = {'a': [1, 2.5, {'b': None}], 'c': 'd', 'e': True}
    event = resources.EventV1(eventId='e1', payload=payload, details={'k': payload}, items=[payload, 3, None])
    calls: dict[str, dict[str, object]] = {}
    response = _client(calls=calls, returnValues={'create_event_v1': event}).post('/events', json={'payload': payload})
    assert calls == {'create_event_v1': {'payload': payload}}
    assert response.json() == {'event': {'eventId': 'e1', 'payload': payload, 'details': {'k': payload}, 'items': [payload, 3, None]}}
    assert _module('exceptions').EventRejectedExceptionV1(payload=payload, message='rejected').to_dict()['fields'] == {'payload': payload}
    with pytest.raises(pydantic.ValidationError):
        resources.EventV1(eventId='e1', payload={'a': object()}, details=None, items=[])


def test_stream_transitions_yield_one_json_line_per_item(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: ChatEvent
    collectionName: ChatEvents
    attributes:
      - name: text
        type: String
transitions:
  - action: CHAT
    responseType: stream
    requestFields:
      - name: message
        type: String
        isRequired: true
    responseField:
      name: event
      type: ChatEvent
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    resources = _module('resources')
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'chat_v1': [resources.ChatEventV1(text='a'), resources.ChatEventV1(text='b')]})
    response = client.post('/chat', json={'message': 'hi'})
    assert [json.loads(line) for line in response.text.splitlines()] == [{'event': {'text': 'a'}}, {'event': {'text': 'b'}}]
    assert calls == {'chat_v1': {'message': 'hi'}}


def test_redirect_transitions_redirect_to_the_returned_location(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
transitions:
  - action: PAYMENT-LINK
    method: GET
    responseType: redirect
    requestFields:
      - name: invoice-no
        type: String
        isRequired: true
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'get_payment_link_v1': 'https://pay.example/1'})
    with pytest.raises(FoundRedirectException) as raisedException:
        client.get('/payment-link?invoiceNo=inv-1')
    assert raisedException.value.location == 'https://pay.example/1'
    assert calls == {'get_payment_link_v1': {'invoiceNo': 'inv-1'}}


def test_serialized_names_rename_attributes_in_json_but_not_in_code(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Transaction
    collectionName: Transactions
    attributes:
      - name: from-address
        type: String
        serializedName: from
      - name: to
        type: String
  - singleName: Payment
    collectionName: Payments
    attributes:
      - name: payment-id
        type: String
        isPrimary: true
    transitions:
      - action: PREPARE
        operatesOn: individual
        requestFields:
          - name: draft
            type: Transaction
            isRequired: true
        responseField:
          name: transaction
          type: Transaction
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    transactionClass = _module('resources').TransactionV1
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'prepare_payment_v1': transactionClass(fromAddress='0xc', to='0xd')})
    response = client.post('/payments/p1/prepare', json={'draft': {'from': '0xa', 'to': '0xb'}})
    assert response.json() == {'transaction': {'from': '0xc', 'to': '0xd'}}
    assert calls == {'prepare_payment_v1': {'paymentId': 'p1', 'draft': transactionClass(fromAddress='0xa', to='0xb')}}
    assert set(transactionClass.model_json_schema(by_alias=True)['properties']) == {'from', 'to'}


def test_action_names_can_contain_digits(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
transitions:
  - action: SYNC-V3-WALLETS
resources:
  - singleName: Wallet
    collectionName: Wallets
    attributes:
      - name: wallet-id
        type: String
        isPrimary: true
    transitions:
      - action: REFRESH-V2
        operatesOn: individual
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={})
    assert client.post('/sync-v3-wallets', json={}).status_code == HTTPStatus.OK
    assert client.post('/wallets/w1/refresh-v2', json={}).status_code == HTTPStatus.OK
    assert calls == {'sync_v3_wallets_v1': {}, 'refresh_v2_wallet_v1': {'walletId': 'w1'}}
    assert hasattr(_module('endpoints'), 'SyncV3WalletsRequest')


def test_query_parameters_fields_receive_every_query_parameter(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
transitions:
  - action: WEBHOOK
    method: GET
    requestFields:
      - name: parameters
        type: Mapping
        mappingKeyType: String
        mappingValueTypes:
          - String
        isRequired: true
        source: query-parameters
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    _client(calls=calls, returnValues={}).get('/webhook?ORDERID=o1&STATUS=9')
    assert calls == {'get_webhook_v1': {'parameters': {'ORDERID': 'o1', 'STATUS': '9'}}}
    assert set(_module('endpoints').GetWebhookRequest.model_fields) == set()


def test_long_integer_identifiers_are_read_from_the_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Order
    collectionName: Orders
    attributes:
      - name: order-id
        type: LongInteger
        isPrimary: true
    transitions:
      - action: GET
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    response = _client(calls=calls, returnValues={'get_order_v1': _module('resources').OrderV1(orderId=5)}).get('/orders/5')
    assert response.json() == {'order': {'orderId': 5}}
    assert calls == {'get_order_v1': {'orderId': 5}}


def test_get_actions_route_before_items_and_read_query_parameters(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Thing
    collectionName: Things
    attributes:
      - name: thing-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
      - action: LATEST
        method: GET
        operatesOn: collection
        responseField:
          name: thing
          type: Thing
transitions:
  - action: STATUS
    method: GET
    requestFields:
      - name: verbose
        type: Boolean
    responseField:
      name: is-healthy
      type: Boolean
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    resources = _module('resources')
    client = _client(calls=calls, returnValues={'get_latest_thing_v1': resources.ThingV1(thingId='t-latest'), 'get_thing_v1': resources.ThingV1(thingId='t1'), 'get_status_v1': True})
    responses = [client.get(path).json() for path in ('/things/latest', '/things/t1', '/status?verbose=true')]
    assert responses == [{'thing': {'thingId': 't-latest'}}, {'thing': {'thingId': 't1'}}, {'isHealthy': True}]
    assert calls == {'get_latest_thing_v1': {}, 'get_thing_v1': {'thingId': 't1'}, 'get_status_v1': {'verbose': True}}


def test_operation_names_follow_the_naming_rule() -> None:
    spec = {
        **yaml.safe_load(BASE_SPEC),
        **yaml.safe_load("""
resources:
  - singleName: Person
    collectionName: People
    attributes:
      - name: person-id
        type: String
        isPrimary: true
      - name: email
        type: String
        isUnique: true
    transitions:
      - action: LIST
      - action: GET
  - singleName: Profile
    collectionName: Profiles
    parentResource: Person
    attributes:
      - name: person-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
  - singleName: Cycle
    collectionName: Cycles
    parentResource: Member
    attributes:
      - name: member-cycle-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
      - action: GET
      - action: CREATE
      - action: ARCHIVE
        operatesOn: individual
      - action: GENERATE-REPORT
        operatesOn: individual
        isIndirectAction: true
      - action: LATEST
        method: GET
        operatesOn: collection
        responseField:
          name: member-cycle
          type: MemberCycle
      - action: REVOKE
        operatesOn: collection
      - action: CREATE-UPLOAD
        operatesOn: collection
        isIndirectAction: true
  - singleName: PostCycleUpdate
    collectionName: PostCycleUpdates
    parentResource: MemberCycle
    attributes:
      - name: member-cycle-post-cycle-update-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
  - singleName: Booking
    collectionName: Bookings
    parentResource: Member
    accessibleFrom:
      - root
    attributes:
      - name: member-booking-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
      - action: GET
  - singleName: Note
    collectionName: Notes
    parentResource: MemberBooking
    accessibleFrom:
      - Member
    attributes:
      - name: member-booking-note-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
  - singleName: Chat
    collectionName: Chats
    parentResource: Member
    attributes:
      - name: member-chat-id
        type: String
        isPrimary: true
  - singleName: Message
    collectionName: Messages
    parentResource: MemberChat
    attributes:
      - name: member-chat-message-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
  - singleName: Thread
    collectionName: Threads
    attributes:
      - name: thread-id
        type: String
        isPrimary: true
    transitions:
      - action: CREATE-READ-URL
        operatesOn: individual
        isIndirectAction: true
      - action: LATEST
        method: GET
        operatesOn: collection
        responseField:
          name: thread
          type: Thread
  - singleName: Message
    collectionName: Messages
    parentResource: Thread
    attributes:
      - name: thread-message-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
transitions:
  - action: RELOAD-ALL-DATA
"""),
    }
    renderableApi = Renderer(target='python-server').build_renderable_api(api=KibaApi.model_validate(spec))
    language = PythonLanguageDefinition()
    names = {f'{language.http_method(operation=operation)} {language.endpoint(operation=operation)}': language.operation_name(operation=operation) for operation in renderableApi.operations}
    assert names == {
        'POST /reload-all-data': 'reload_all_data',
        'GET /people': 'list_people',
        'GET /people/{personId:str}': 'get_person',
        'GET /people/email/{email:str}': 'get_person_by_email',
        'GET /people/{personId:str}/profile': 'get_profile_for_person',
        'GET /members/{memberId:str}/cycles': 'list_cycles_for_member',
        'GET /members/{memberId:str}/cycles/{memberCycleId:str}': 'get_cycle_for_member',
        'POST /members/{memberId:str}/cycles': 'create_cycle_for_member',
        'POST /members/{memberId:str}/cycles/{memberCycleId:str}/archive': 'archive_cycle_for_member',
        'POST /members/{memberId:str}/cycles/{memberCycleId:str}/generate-report': 'generate_report_for_member_cycle',
        'GET /members/{memberId:str}/cycles/latest': 'get_latest_cycle_for_member',
        'POST /members/{memberId:str}/cycles/revoke': 'revoke_cycles_for_member',
        'POST /members/{memberId:str}/cycles/create-upload': 'create_upload_for_member_cycles',
        'GET /members/{memberId:str}/cycles/{memberCycleId:str}/post-cycle-updates': 'list_post_cycle_updates_for_member_cycle',
        'GET /member-bookings': 'list_member_bookings',
        'GET /member-bookings/{memberBookingId:str}': 'get_member_booking',
        'GET /members/{memberId:str}/bookings': 'list_bookings_for_member',
        'GET /members/{memberId:str}/bookings/{memberBookingId:str}': 'get_booking_for_member',
        'GET /members/{memberId:str}/bookings/{memberBookingId:str}/notes': 'list_notes_for_member_booking',
        'GET /members/{memberId:str}/booking-notes': 'list_booking_notes_for_member',
        'GET /members/{memberId:str}/chats/{memberChatId:str}/messages': 'list_messages_for_member_chat',
        'POST /threads/{threadId:str}/create-read-url': 'create_read_url_for_thread',
        'GET /threads/latest': 'get_latest_thread',
        'GET /threads/{threadId:str}/messages/{threadMessageId:str}': 'get_message_for_thread',
    }


def test_child_resources_are_named_with_their_parents_but_routed_with_their_own_names(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
  - singleName: Chat
    collectionName: Chats
    parentResource: Member
    accessibleFrom:
      - root
    attributes:
      - name: member-chat-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
  - singleName: Message
    collectionName: Messages
    parentResource: MemberChat
    attributes:
      - name: member-chat-message-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
  - singleName: Thread
    collectionName: Threads
    attributes:
      - name: thread-id
        type: String
        isPrimary: true
  - singleName: Message
    collectionName: Messages
    parentResource: Thread
    attributes:
      - name: thread-message-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    resources = _module('resources')
    calls: dict[str, dict[str, object]] = {}
    client = _client(
        calls=calls,
        returnValues={
            'list_member_chats_v1': [],
            'list_chats_for_member_v1': [resources.MemberChatV1(memberChatId='c1')],
            'list_messages_for_member_chat_v1': [resources.MemberChatMessageV1(memberChatMessageId='x1')],
            'get_message_for_thread_v1': resources.ThreadMessageV1(threadMessageId='y1'),
        },
    )
    responses = [client.get(path).json() for path in ('/member-chats', '/members/m1/chats', '/members/m1/chats/c1/messages', '/threads/t1/messages/y1')]
    assert responses == [{'memberChats': []}, {'memberChats': [{'memberChatId': 'c1'}]}, {'memberChatMessages': [{'memberChatMessageId': 'x1'}]}, {'threadMessage': {'threadMessageId': 'y1'}}]
    assert calls == {
        'list_member_chats_v1': {},
        'list_chats_for_member_v1': {'memberId': 'm1'},
        'list_messages_for_member_chat_v1': {'memberId': 'm1', 'memberChatId': 'c1'},
        'get_message_for_thread_v1': {'threadId': 't1', 'threadMessageId': 'y1'},
    }


def test_nested_resource_types_work_in_any_declaration_order(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Order
    collectionName: Orders
    attributes:
      - name: order-id
        type: String
        isPrimary: true
      - name: lines
        type: List
        listValueTypes:
          - OrderLine
      - name: first-line
        type: OrderLine
        isNullable: true
      - name: tags
        type: List
        listValueTypes:
          - String
        isNullable: true
    transitions:
      - action: GET
  - singleName: OrderLine
    collectionName: OrderLines
    attributes:
      - name: name
        type: String
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    resources = _module('resources')
    order = resources.OrderV1(orderId='o1', lines=[{'name': 'a'}], firstLine={'name': 'a'}, tags=None)
    response = _client(calls={}, returnValues={'get_order_v1': order}).get('/orders/o1')
    assert response.json() == {'order': {'orderId': 'o1', 'lines': [{'name': 'a'}], 'firstLine': {'name': 'a'}, 'tags': None}}
    with pytest.raises(pydantic.ValidationError):
        resources.OrderV1(orderId='o1', lines=[], firstLine=None, tags=[None])


def test_create_accepts_request_fields_alongside_settable_attributes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Note
    collectionName: Notes
    attributes:
      - name: note-id
        type: String
        isPrimary: true
      - name: text
        type: String
        isSettable: true
    transitions:
      - action: CREATE
        requestFields:
          - name: should-notify
            type: Boolean
            isRequired: true
          - name: notify-message
            type: String
          - name: is-urgent
            type: Boolean
            defaultValue: false
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'create_note_v1': _module('resources').NoteV1(noteId='n1', text='hi')})
    response = client.post('/notes', json={'text': 'hi', 'shouldNotify': True})
    assert response.json() == {'note': {'noteId': 'n1', 'text': 'hi'}}
    assert calls == {'create_note_v1': {'text': 'hi', 'shouldNotify': True, 'notifyMessage': None, 'isUrgent': False}}
    with pytest.raises(BadRequestException, match='shouldNotify: Field required'):
        client.post('/notes', json={'text': 'hi'})


def test_update_accepts_request_fields_alongside_updatable_attributes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Note
    collectionName: Notes
    attributes:
      - name: note-id
        type: String
        isPrimary: true
      - name: text
        type: String
        isUpdatable: true
    transitions:
      - action: UPDATE
        requestFields:
          - name: should-notify
            type: Boolean
            defaultValue: false
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'update_note_v1': _module('resources').NoteV1(noteId='n1', text='hi')})
    client.patch('/notes/n1', json={'shouldNotify': True})
    notifyOnlyCall = calls['update_note_v1']
    client.patch('/notes/n1', json={'text': 'hi'})
    assert notifyOnlyCall == {'noteId': 'n1', 'text': UNDEFINED, 'shouldNotify': True}
    assert calls['update_note_v1'] == {'noteId': 'n1', 'text': 'hi', 'shouldNotify': False}


def test_exceptions_with_and_without_fields_round_trip(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
exceptions:
  - name: OrderLockedException
    statusCode: 409
  - name: OrderLimitException
    statusCode: 400
    fields:
      - name: limit
        type: Integer
        isRequired: true
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    exceptions = _module('exceptions')
    lockedException = exceptions.OrderLockedExceptionV1(message='locked')
    limitException = exceptions.OrderLimitExceptionV1(limit=3, message='too many')
    roundTrippedException = exceptions.OrderLimitExceptionV1.from_dict(limitException.to_dict())
    assert (lockedException.statusCode, lockedException.to_dict()['fields']) == (409, {})
    assert limitException.to_dict()['fields'] == {'limit': 3}
    assert (roundTrippedException.limit, roundTrippedException.message) == (3, 'too many')


def test_enums_constrain_resources_requests_and_responses(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
enums:
  - name: ViewKind
    values: [member, cycle-start]
resources:
  - singleName: View
    collectionName: Views
    attributes:
      - name: view-id
        type: String
        isPrimary: true
      - name: kind
        type: ViewKind
      - name: sizes
        type: List
        listValueTypes: [Enum]
        enumValues: [small, large]
    transitions:
      - action: LIST
        requestFields:
          - name: kind
            type: ViewKind
transitions:
  - action: RESIZE
    requestFields:
      - name: size
        type: Enum
        enumValues: [small, large]
        isRequired: true
    responseField:
      name: kind
      type: ViewKind
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    resources = _module('resources')
    view = resources.ViewV1(viewId='v1', kind='cycle-start', sizes=['small'])
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'list_views_v1': [view], 'resize_v1': 'member'})
    listResponse = client.get('/views', params={'kind': 'cycle-start'})
    resizeResponse = client.post('/resize', json={'size': 'large'})
    assert listResponse.json() == {'views': [{'viewId': 'v1', 'kind': 'cycle-start', 'sizes': ['small']}]}
    assert resizeResponse.json() == {'kind': 'member'}
    assert calls == {'list_views_v1': {'kind': 'cycle-start'}, 'resize_v1': {'size': 'large'}}
    with pytest.raises(BadRequestException, match="size: Input should be 'small' or 'large'"):
        client.post('/resize', json={'size': 'huge'})
    with pytest.raises(pydantic.ValidationError):
        resources.ViewV1(viewId='v2', kind='other', sizes=[])


ONE_OF_SPEC = """
enums:
  - name: TableKind
    values: [table]
oneOfs:
  - name: ViewContent
    discriminator: kind
    types: [ChartContent, TableContent]
resources:
  - singleName: Panel
    collectionName: Panels
    attributes:
      - name: panel-id
        type: String
        isPrimary: true
      - name: contents
        type: List
        listValueTypes: [ViewContent]
      - name: pinned
        type: ViewContent
        isNullable: true
    transitions:
      - action: GET
  - singleName: ChartContent
    collectionName: ChartContents
    attributes:
      - name: kind
        type: Enum
        enumValues: [chart]
      - name: points
        type: List
        listValueTypes: [Float]
  - singleName: TableContent
    collectionName: TableContents
    attributes:
      - name: kind
        type: TableKind
      - name: rows
        type: List
        listValueTypes: [String]
transitions:
  - action: RENDER
    requestFields:
      - name: content
        type: ViewContent
        isRequired: true
    responseField:
      name: panel
      type: Panel
"""


def test_one_of_fields_pick_the_member_named_by_the_discriminator(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(specYaml=ONE_OF_SPEC, outputDirectory=tmp_path, monkeypatch=monkeypatch)
    resources = _module('resources')
    panel = resources.PanelV1.model_validate({'panelId': 'p1', 'contents': [{'kind': 'chart', 'points': [1.5]}, {'kind': 'table', 'rows': ['a']}], 'pinned': None})
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'render_v1': panel})
    response = client.post('/render', json={'content': {'kind': 'table', 'rows': ['x']}})
    assert [type(content).__name__ for content in panel.contents] == ['ChartContentV1', 'TableContentV1']
    assert calls['render_v1']['content'] == resources.TableContentV1(kind='table', rows=['x'])
    assert response.json() == {'panel': {'panelId': 'p1', 'contents': [{'kind': 'chart', 'points': [1.5]}, {'kind': 'table', 'rows': ['a']}], 'pinned': None}}
    with pytest.raises(BadRequestException, match="content: Input tag 'graph' found using 'kind' does not match any of the expected tags"):
        client.post('/render', json={'content': {'kind': 'graph', 'rows': []}})


def test_file_fields_receive_multipart_uploads_with_their_form_fields(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
transitions:
  - action: UPLOAD-SCAN
    requestFields:
      - name: file
        type: File
        isRequired: true
      - name: page-count
        type: Integer
      - name: quality
        type: Enum
        enumValues: [low, high]
    responseField:
      name: size
      type: Integer
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'upload_scan_v1': 12})
    response = client.post('/upload-scan', files={'file': ('scan.dcm', b'scan-content', 'application/dicom')}, data={'pageCount': '3', 'quality': 'high'})
    assert response.json() == {'size': 12}
    uploadedFile = calls['upload_scan_v1']['file']
    assert (uploadedFile.filename, uploadedFile.contentType, uploadedFile.content) == ('scan.dcm', 'application/dicom', b'scan-content')  # ty: ignore[missing-attribute]
    assert (calls['upload_scan_v1']['pageCount'], calls['upload_scan_v1']['quality']) == (3, 'high')
    with pytest.raises(BadRequestException, match='file: Field required'):
        client.post('/upload-scan', files={'other': ('other.txt', b'other', 'text/plain')}, data={'pageCount': '3'})


def test_rate_limits_apply_by_default_unless_a_transition_overrides_or_opts_out(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
rateLimits:
  - name: two-per-minute
    perMinute: 2
    keyBy: ip
  - name: three-per-minute
    perMinute: 3
    keyBy: ip
defaultRateLimit: two-per-minute
transitions:
  - action: LIMITED-BY-DEFAULT
  - action: LIMITED-BY-OVERRIDE
    rateLimit: three-per-minute
  - action: NOT-LIMITED
    rateLimit: none
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    client = TestClient(OriginIpMiddleware(app=_client(calls={}, returnValues={}).app))

    def allowed_calls(path: str) -> int:
        for callCount in range(5):
            try:
                client.post(path, json={})
            except TooManyRequestsException:
                return callCount
        return 5

    assert (allowed_calls('/limited-by-default'), allowed_calls('/limited-by-override'), allowed_calls('/not-limited')) == (2, 3, 5)
    assert 'rateLimitExemptionResolver' not in inspect.signature(_module('api').create_routes).parameters


class _ApiKeyExemptionResolver:
    async def is_rate_limit_exempt(self, *, exemption: str, request: KibaApiRequest[pydantic.BaseModel]) -> bool:
        return exemption == 'partner' and request.headers.get('x-api-key') is not None


def test_rate_limit_exemptions_skip_the_limit_for_requests_the_resolver_exempts(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
rateLimits:
  - name: sign-up
    perMinute: 1
    keyBy: ip
    exemption: partner
  - name: other
    perMinute: 1
    keyBy: ip
transitions:
  - action: SIGN-UP
    rateLimit: sign-up
  - action: OTHER
    rateLimit: other
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    client = TestClient(OriginIpMiddleware(app=Starlette(routes=_routes(calls={}, returnValues={}, rateLimitExemptionResolver=_ApiKeyExemptionResolver()))))
    partnerHeaders = {'x-api-key': 'key'}
    assert [client.post('/sign-up', json={}, headers=partnerHeaders).status_code for _ in range(3)] == [HTTPStatus.OK] * 3
    assert client.post('/sign-up', json={}).status_code == HTTPStatus.OK
    with pytest.raises(TooManyRequestsException):
        client.post('/sign-up', json={})
    assert client.post('/other', json={}, headers=partnerHeaders).status_code == HTTPStatus.OK
    with pytest.raises(TooManyRequestsException):
        client.post('/other', json={}, headers=partnerHeaders)


def test_big_int_fields_are_ints_in_code_and_strings_in_json(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Position
    collectionName: Positions
    attributes:
      - name: position-id
        type: String
        isPrimary: true
      - name: amount-raw
        type: BigInt
    transitions:
      - action: WITHDRAW
        operatesOn: individual
        requestFields:
          - name: amount-raw
            type: BigInt
            isRequired: true
        responseField:
          name: position
          type: Position
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    bigAmount = 123456789012345678901234567
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'withdraw_position_v1': _module('resources').PositionV1(positionId='p1', amountRaw=bigAmount)})
    response = client.post('/positions/p1/withdraw', json={'amountRaw': str(bigAmount)})
    assert calls['withdraw_position_v1'] == {'positionId': 'p1', 'amountRaw': bigAmount}
    assert response.json() == {'position': {'positionId': 'p1', 'amountRaw': str(bigAmount)}}
    client.post('/positions/p1/withdraw', json={'amountRaw': 5})
    assert calls['withdraw_position_v1'] == {'positionId': 'p1', 'amountRaw': 5}
    with pytest.raises(BadRequestException):
        client.post('/positions/p1/withdraw', json={'amountRaw': 'lots'})
    assert _module('resources').PositionV1.model_json_schema()['properties']['amountRaw'] == {'title': 'Amountraw', 'type': 'string'}


def test_uuid_fields_parse_uuids_and_reject_other_strings(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: Uuid
        isPrimary: true
      - name: friend-ids
        type: List
        listValueTypes: [Uuid]
    transitions:
      - action: GET
      - action: INVITE
        operatesOn: individual
        requestFields:
          - name: invitee-id
            type: Uuid
            isRequired: true
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    memberId = uuid.UUID('a0b1c2d3-e4f5-4a6b-8c7d-0e1f2a3b4c5d')
    friendId = uuid.UUID('0e1f2a3b-4c5d-4e6f-8a7b-9c0d1e2f3a4b')
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'get_member_v1': {'memberId': memberId, 'friendIds': [friendId]}})
    assert client.get('/members/A0B1C2D3-E4F5-4A6B-8C7D-0E1F2A3B4C5D').json() == {'member': {'memberId': str(memberId), 'friendIds': [str(friendId)]}}
    assert calls['get_member_v1'] == {'memberId': memberId}
    client.post(f'/members/{memberId}/invite', json={'inviteeId': friendId.hex})
    assert calls['invite_member_v1'] == {'memberId': memberId, 'inviteeId': friendId}
    with pytest.raises(BadRequestException):
        client.get('/members/not-a-uuid')
    with pytest.raises(BadRequestException):
        client.post(f'/members/{memberId}/invite', json={'inviteeId': 'not-a-uuid'})
    with pytest.raises(pydantic.ValidationError):
        _module('resources').MemberV1(memberId=memberId, friendIds=['not-a-uuid'])


def test_authentication_policies_can_use_underscores(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
defaultAuthentication: resource_owner
transitions:
  - action: PING
  - action: PONG
    authentication: admin_user
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    authResolver = _AuthResolver()
    client = _client(calls={}, returnValues={}, authResolver=authResolver)
    client.post('/ping', json={})
    client.post('/pong', json={})
    assert authResolver.policies == ['resource_owner', 'admin_user']


class _ExtensionRecorder:
    def __init__(self) -> None:
        self.extensions: dict[str, object] = {}

    def update_document(self, document: dict[str, object]) -> None:
        pass

    def update_operation(self, *, route: EndpointInfo, metadata: RouteMetadata, operation: dict[str, object]) -> None:  # noqa: ARG002
        self.extensions[str(operation['operationId'])] = metadata.get('extensions')


def test_documentation_fields_reach_the_openapi_document(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
        description: The member's id.
      - name: name
        type: String
        description: Display name.
    transitions:
      - action: GET
        operationId: getMember
        summary: Get a member
        description: Returns one member.
        tags: [Members]
        extensions: {deprecated: true}
transitions:
  - action: RENAME
    operationId: rename
    summary: Rename
    requestFields:
      - name: name
        type: String
        isRequired: true
        description: The new name.
      - name: reason
        type: String
        description: Why it changed.
    responseField:
      name: is-renamed
      type: Boolean
      description: Whether the name changed.
  - action: PING
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    extensionRecorder = _ExtensionRecorder()
    schemaGenerator = OpenApiSchemaGenerator(title='Test', version='1', description='', tags=[OpenApiTag(name='Members')], securitySchemes=[], extensions=[extensionRecorder])
    document = schemaGenerator.get_schema(routes=_routes(calls={}, returnValues={}))
    paths = typing.cast(dict[str, dict[str, dict[str, typing.Any]]], document['paths'])  # noqa: TID251
    schemas = typing.cast(dict[str, dict[str, typing.Any]], typing.cast(dict[str, object], document['components'])['schemas'])  # noqa: TID251
    getMember = paths['/members/{memberId}']['get']
    assert (getMember['operationId'], getMember['summary'], getMember['description'], getMember['tags']) == ('getMember', 'Get a member', 'Returns one member.', ['Members'])
    assert getMember['parameters'][0]['schema']['description'] == "The member's id."
    assert schemas['MemberV1']['properties']['name']['description'] == 'Display name.'
    renameBody = paths['/rename']['post']['requestBody']['content']['application/json']['schema']
    assert (renameBody['properties']['name']['description'], renameBody['properties']['reason']['description'], renameBody['required']) == ('The new name.', 'Why it changed.', ['name'])
    assert schemas['RenameResponse']['properties']['isRenamed']['description'] == 'Whether the name changed.'
    assert set(paths) == {'/members/{memberId}', '/rename'}
    assert extensionRecorder.extensions == {'getMember': {'deprecated': True}, 'rename': {}}


def test_get_lookups_derive_their_operation_ids_from_the_get(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
      - name: email-address
        type: String
        isUnique: true
    transitions:
      - action: GET
        operationId: getMember
        summary: Get a member
        tags: [Members]
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    schemaGenerator = OpenApiSchemaGenerator(title='Test', version='1', description='', tags=[OpenApiTag(name='Members')], securitySchemes=[], extensions=[])
    paths = typing.cast(dict[str, dict[str, dict[str, typing.Any]]], schemaGenerator.get_schema(routes=_routes(calls={}, returnValues={}))['paths'])  # noqa: TID251
    assert {path: (operations['get']['operationId'], operations['get']['summary'], operations['get']['tags']) for path, operations in paths.items()} == {
        '/members/{memberId}': ('getMember', 'Get a member', ['Members']),
        '/members/email-address/{emailAddress}': ('getMemberByEmailAddress', 'Get a member', ['Members']),
    }


def test_child_resources_can_keep_their_own_names_under_their_parent(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: User
    collectionName: Users
    attributes:
      - name: user-id
        type: String
        isPrimary: true
  - singleName: Agent
    collectionName: Agents
    parentResource: User
    overrides:
      shouldPrefixParentName: false
    attributes:
      - name: agent-id
        type: String
        isPrimary: true
      - name: name
        type: String
    transitions:
      - action: GET
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    client = _client(calls=calls, returnValues={'get_agent_for_user_v1': _module('resources').AgentV1(agentId='a1', name='Ann')})
    assert client.get('/users/u1/agents/a1').json() == {'agent': {'agentId': 'a1', 'name': 'Ann'}}
    assert calls == {'get_agent_for_user_v1': {'userId': 'u1', 'agentId': 'a1'}}


def test_standard_transitions_can_rename_their_response_field(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Note
    collectionName: Notes
    attributes:
      - name: note-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
        overrides:
          responseFieldName: items
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    client = _client(calls={}, returnValues={'list_notes_v1': [_module('resources').NoteV1(noteId='n1')]})
    assert client.get('/notes').json() == {'items': [{'noteId': 'n1'}]}


def test_child_resources_can_be_looked_up_by_fields_unique_in_their_parent(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(
        specYaml="""
resources:
  - singleName: Chain
    collectionName: Chains
    attributes:
      - name: chain-id
        type: Integer
        isPrimary: true
  - singleName: Asset
    collectionName: Assets
    parentResource: Chain
    accessibleFrom:
      - root
    attributes:
      - name: chain-asset-id
        type: Integer
        isPrimary: true
      - name: address
        type: String
        isUniqueInParent: true
      - name: symbol
        type: String
        isUniqueInParent: true
    transitions:
      - action: GET
""",
        outputDirectory=tmp_path,
        monkeypatch=monkeypatch,
    )
    calls: dict[str, dict[str, object]] = {}
    asset = _module('resources').ChainAssetV1(chainAssetId=7, address='0xabc', symbol='USDC')
    client = _client(calls=calls, returnValues={'get_asset_by_address_for_chain_v1': asset, 'get_asset_by_symbol_for_chain_v1': asset, 'get_chain_asset_v1': asset})
    assetJson = {'chainAsset': {'chainAssetId': 7, 'address': '0xabc', 'symbol': 'USDC'}}
    assert client.get('/chains/8453/assets/address/0xabc').json() == assetJson
    assert client.get('/chains/8453/assets/symbol/USDC').json() == assetJson
    assert client.get('/chain-assets/7').json() == assetJson
    assert client.get('/chain-assets/address/0xabc').status_code == HTTPStatus.NOT_FOUND
    assert calls == {'get_asset_by_address_for_chain_v1': {'chainId': 8453, 'address': '0xabc'}, 'get_asset_by_symbol_for_chain_v1': {'chainId': 8453, 'symbol': 'USDC'}, 'get_chain_asset_v1': {'chainAssetId': 7}}


@pytest.mark.parametrize(
    ('specYaml', 'expectedErrors'),
    [
        pytest.param(
            """
transitions:
  - action: IMPORT
    requestFields:
      - name: class
        type: String
""",
            ['"import" is not a valid Python name', '"class" is not a valid Python name'],
            id='python-keywords',
        ),
        pytest.param(
            """
resources:
  - singleName: Person
    collectionName: People
    attributes:
      - name: person-id
        type: String
        isPrimary: true
      - name: email
        type: String
        isUnique: true
    transitions:
      - action: GET
  - singleName: PersonByEmail
    collectionName: PeopleByEmail
    attributes:
      - name: person-by-email-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
""",
            ['Duplicate operation name get_person_by_email'],
            id='duplicate-operation-names',
        ),
        pytest.param(
            """
resources:
  - singleName: Person
    collectionName: People
    attributes:
      - name: person-id
        type: String
        isPrimary: true
      - name: name
        type: String
        isSettable: true
    transitions:
      - action: CREATE
transitions:
  - action: PEOPLE
""",
            ['Duplicate route: POST /people'],
            id='duplicate-routes',
        ),
        pytest.param(
            """
resources:
  - singleName: Tag
    collectionName: Tags
    attributes:
      - name: label
        type: String
    transitions:
      - action: LIST
      - action: GET
  - singleName: Person
    collectionName: People
    attributes:
      - name: person-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
  - singleName: Profile
    collectionName: Profiles
    parentResource: Person
    attributes:
      - name: person-id
        type: String
        isPrimary: true
      - name: bio
        type: String
        isSettable: true
    transitions:
      - action: CREATE
""",
            ['Transitions with no endpoint: Tag GET, PersonProfile CREATE.'],
            id='transitions-without-endpoints',
        ),
        pytest.param(
            """
resources:
  - singleName: Thing
    collectionName: Things
    attributes:
      - name: thing-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
        method: POST
""",
            ['Only custom transitions can set a method: GET'],
            id='method-on-standard-transition',
        ),
        pytest.param(
            """
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
  - singleName: Note
    collectionName: Notes
    parentResource: Member
    attributes:
      - name: member-note-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
      - action: GET
  - singleName: Reply
    collectionName: Replies
    parentResource: Note
    attributes:
      - name: reply-id
        type: String
        isPrimary: true
  - singleName: MemberNote
    collectionName: MemberNotes
    attributes:
      - name: member-note-id
        type: String
        isPrimary: true
""",
            ['Duplicate type name: MemberNote', 'Unknown parent resource Note for Reply'],
            id='child-resource-naming',
        ),
        pytest.param(
            """
resources:
  - singleName: Thing
    collectionName: Things
    attributes:
      - name: thing-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
        isIndirectAction: true
""",
            ['Only custom transitions can be indirect actions: GET'],
            id='indirect-action-on-standard-transition',
        ),
        pytest.param(
            """
resources:
  - singleName: Note
    collectionName: Notes
    attributes:
      - name: note-id
        type: String
        isPrimary: true
      - name: text
        type: String
        isSettable: true
    transitions:
      - action: CREATE
        requestFields:
          - name: text
            type: Integer
""",
            ['Duplicate parameter text on POST /notes'],
            id='create-request-field-duplicates-attribute',
        ),
        pytest.param(
            """
resources:
  - singleName: Note
    collectionName: Notes
    attributes:
      - name: note-id
        type: String
        isPrimary: true
      - name: text
        type: String
        isUpdatable: true
    transitions:
      - action: UPDATE
        requestFields:
          - name: text
            type: Integer
""",
            ['Duplicate parameter text on PATCH /notes/{noteId:str}'],
            id='update-request-field-duplicates-attribute',
        ),
        pytest.param(
            """
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
  - singleName: Note
    collectionName: Notes
    parentResource: Member
    accessibleFrom:
      - Member
    attributes:
      - name: member-note-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
  - singleName: Thing
    collectionName: Things
    accessibleFrom:
      - root
    attributes:
      - name: thing-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
""",
            ['MemberNote is already accessible from Member', 'Thing is already accessible from root'],
            id='accessible-from-existing-route',
        ),
        pytest.param(
            """
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
  - singleName: Team
    collectionName: Teams
    attributes:
      - name: team-id
        type: String
        isPrimary: true
  - singleName: Note
    collectionName: Notes
    parentResource: Member
    accessibleFrom:
      - Team
    attributes:
      - name: member-note-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
""",
            ['MemberNote can only be accessible from root or an ancestor, not Team'],
            id='accessible-from-non-ancestor',
        ),
        pytest.param(
            """
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
  - singleName: Note
    collectionName: Notes
    parentResource: Member
    attributes:
      - name: note-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
""",
            ['Primary attribute of MemberNote must be member-note-id, found note-id'],
            id='primary-attribute-without-full-name',
        ),
        pytest.param(
            """
resources:
  - singleName: Thing
    collectionName: Things
    attributes:
      - name: thing-id
        type: String
        isPrimary: true
    transitions:
      - action: LIST
        responseType: stream
""",
            ['Only custom transitions can set a responseType: LIST'],
            id='response-type-on-standard-transition',
        ),
        pytest.param(
            """
transitions:
  - action: TAIL
    responseType: stream
  - action: LINK
    responseType: redirect
    responseField:
      name: url
      type: String
  - action: WEBHOOK
    method: GET
    requestFields:
      - name: params
        type: String
        source: query-parameters
""",
            [
                'tail: stream transitions need a responseField',
                'link: redirect transitions cannot have a responseField',
                'webhook: query-parameters field params must be a Mapping of String to String',
            ],
            id='invalid-sources-and-response-types',
        ),
        pytest.param(
            """
enums:
  - name: Note
    values: [a]
resources:
  - singleName: Note
    collectionName: Notes
    attributes:
      - name: note-id
        type: String
        isPrimary: true
""",
            ['Duplicate type name: Note'],
            id='duplicate-enum-name',
        ),
        pytest.param(
            """
resources:
  - singleName: Scan
    collectionName: Scans
    attributes:
      - name: scan-id
        type: String
        isPrimary: true
      - name: image
        type: File
    transitions:
      - action: GET
      - action: LIST
        requestFields:
          - name: image
            type: File
transitions:
  - action: UPLOAD
    requestFields:
      - name: images
        type: List
        listValueTypes: [File]
      - name: tags
        type: List
        listValueTypes: [String]
  - action: DOWNLOAD
    responseField:
      name: image
      type: File
""",
            [
                'GET: only POST transitions can have File fields',
                'upload: field images cannot be sent with File fields',
                'upload: field tags cannot be sent with File fields',
                'download: response field image cannot be a File',
                'Attribute image of Scan cannot be a File',
            ],
            id='invalid-file-fields',
        ),
        pytest.param(
            """
oneOfs:
  - name: Content
    discriminator: kind
    types: [Chart, Table, Graph, Text]
resources:
  - singleName: Chart
    collectionName: Charts
    attributes:
      - name: kind
        type: Enum
        enumValues: [chart]
  - singleName: Table
    collectionName: Tables
    attributes:
      - name: kind
        type: Enum
        enumValues: [chart]
  - singleName: Graph
    collectionName: Graphs
    attributes:
      - name: kind
        type: String
  - singleName: Text
    collectionName: Texts
    attributes:
      - name: body
        type: String
""",
            [
                'kind of Graph must be a non-nullable Enum with one value to be part of Content',
                'Text needs a kind attribute to be part of Content',
                'Content has more than one kind chart',
            ],
            id='invalid-one-of',
        ),
        pytest.param(
            """
rateLimits:
  - name: standard
    perMinute: 10
  - name: standard
    perHour: 100
  - name: none
    perMinute: 10
  - name: empty
""",
            [
                'Duplicate rate limit: standard',
                'Rate limit none is reserved for transitions without a rate limit',
                'Rate limit empty needs at least one of perMinute, perFiveMinutes, perHour or perDay',
            ],
            id='invalid-rate-limits',
        ),
        pytest.param(
            """
rateLimits:
  - name: per-user
    perMinute: 10
transitions:
  - action: PING
    rateLimit: missing
  - action: PONG
    rateLimit: per-user
  - action: PANG
    authentication: member
    rateLimit: per-user
""",
            [
                'ping: unknown rate limit missing',
                'pong: rate limit per-user is keyed by user, so the transition needs authentication',
            ],
            id='invalid-transition-rate-limits',
        ),
        pytest.param(
            """
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
  - singleName: Note
    collectionName: Notes
    parentResource: Member
    accessibleFrom:
      - root
    attributes:
      - name: member-note-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
        operationId: getNote
transitions:
  - action: PING
    operationId: ping
  - action: PONG
    operationId: ping
""",
            [
                'Duplicate operationId: getNote',
                'Duplicate operationId: ping',
            ],
            id='duplicate-operation-ids',
        ),
        pytest.param(
            """
resources:
  - singleName: Note
    collectionName: Notes
    attributes:
      - name: note-id
        type: String
        isPrimary: true
    transitions:
      - action: ARCHIVE
        operatesOn: individual
        overrides:
          responseFieldName: archived
        responseField:
          name: note
          type: Note
""",
            ['Only GET, LIST, CREATE and UPDATE transitions can override responseFieldName: ARCHIVE'],
            id='response-field-name-on-custom-transition',
        ),
        pytest.param(
            """
resources:
  - singleName: Asset
    collectionName: Assets
    attributes:
      - name: asset-id
        type: Integer
        isPrimary: true
      - name: address
        type: String
        isUniqueInParent: true
    transitions:
      - action: GET
""",
            ['Asset can only have isUniqueInParent attributes when it is a (not one-to-one) child resource'],
            id='unique-in-parent-without-parent',
        ),
        pytest.param(
            """
transitions:
  - action: SEARCH
    requestFields:
      - name: query
        type: String
        minValue: 1
      - name: limit
        type: Integer
        pattern: '^[0-9]+$'
        maxLength: 3
      - name: page
        type: Integer
        minValue: 5
        maxValue: 1
      - name: tags
        type: List
        listValueTypes:
          - String
        minLength: 3
        maxLength: 2
""",
            [
                'query on SEARCH: minValue and maxValue need a number type, not String',
                'limit on SEARCH: pattern needs a String type, not Integer',
                'limit on SEARCH: minLength and maxLength need a String or List type, not Integer',
                'page on SEARCH: minValue is greater than maxValue',
                'tags on SEARCH: minLength is greater than maxLength',
            ],
            id='misused-constraints',
        ),
        pytest.param(
            """
resources:
  - singleName: Wallet
    collectionName: Wallets
    attributes:
      - name: wallet-id
        type: String
        isPrimary: true
        serializedName: id
      - name: owner-address
        type: String
        serializedName: to
      - name: to
        type: String
    transitions:
      - action: GET
""",
            [
                'wallet-id on Wallet cannot have a serializedName because it is sent in requests',
                'Duplicate serialized name to on Wallet',
            ],
            id='misused-serialized-names',
        ),
    ],
)
def test_rejects_specs_that_cannot_be_generated(specYaml: str, expectedErrors: list[str], tmp_path: pathlib.Path) -> None:
    with pytest.raises(SemanticValidationException) as raisedException:
        _render(specYaml=specYaml, outputDirectory=tmp_path)
    errorMessage = raisedException.value.message or ''
    for expectedError in expectedErrors:
        assert expectedError in errorMessage


def test_rejects_malformed_versions(tmp_path: pathlib.Path) -> None:
    with pytest.raises(SyntacticValidationException):
        _render(specYaml='version: 1x2x3', outputDirectory=tmp_path)


def test_builds_only_the_service_package_into_the_output_directory(tmp_path: pathlib.Path) -> None:
    outputDirectory = tmp_path / 'out'
    (outputDirectory / 'other_package').mkdir(parents=True)
    (outputDirectory / 'application.py').write_text('app = None\n')
    (outputDirectory / 'other_package' / 'module.py').write_text('value = 1\n')
    changedPaths = _render(specYaml='transitions: []', outputDirectory=tmp_path)
    assert all(path.relative_to(outputDirectory).parts[0] == PACKAGE_NAME for path in changedPaths)
    assert (outputDirectory / PACKAGE_NAME / 'v1' / 'api.py').is_file()
    assert (outputDirectory / 'application.py').read_text() == 'app = None\n'
    assert (outputDirectory / 'other_package' / 'module.py').read_text() == 'value = 1\n'


def test_rebuilds_only_rewrite_changed_files_and_remove_stale_ones(tmp_path: pathlib.Path) -> None:
    specYaml = """
transitions:
  - action: PING
"""
    packageDirectory = tmp_path / 'out' / PACKAGE_NAME
    _render(specYaml=specYaml, outputDirectory=tmp_path)
    (packageDirectory / 'stale.py').write_text('')
    (packageDirectory / '__pycache__').mkdir()
    (packageDirectory / '__pycache__' / 'cached.pyc').write_bytes(b'')
    assert _render(specYaml=specYaml, outputDirectory=tmp_path) == [packageDirectory / 'stale.py']
    assert not (packageDirectory / 'stale.py').exists()
    assert (packageDirectory / '__pycache__' / 'cached.pyc').exists()
    changedPaths = _render(specYaml=f'{specYaml}  - action: PONG\n', outputDirectory=tmp_path)
    assert set(changedPaths) == {packageDirectory / 'v1' / 'api.py', packageDirectory / 'v1' / 'endpoints.py', packageDirectory / 'v1' / 'internal.py'}


REBUILT_EXIT_CODE = 7
WATCH_COMMAND_SCRIPT = f"""
import pathlib
import sys
import time

import yaml

apiPath = pathlib.Path(sys.argv[1]) / 'genie_test_api' / 'v1' / 'api.py'
specPath = pathlib.Path(sys.argv[2])
if 'pong' in apiPath.read_text():
    sys.exit(2)
spec = yaml.safe_load(specPath.read_text())
spec['transitions'].append({{'action': 'PONG'}})
specPath.write_text(yaml.safe_dump(spec))
for _ in range(100):
    if 'pong' in apiPath.read_text():
        sys.exit({REBUILT_EXIT_CODE})
    time.sleep(0.1)
sys.exit(3)
"""


def test_watch_builds_before_running_the_command_rebuilds_while_it_runs_and_returns_its_exit_code(tmp_path: pathlib.Path) -> None:
    specPath = write_spec(specYaml='transitions:\n  - action: PING\n', directory=tmp_path)
    outputDirectory = tmp_path / 'out'
    returnCode = watch(specPath=specPath, target='python-server', outputDirectoryPath=outputDirectory, command=[sys.executable, '-c', WATCH_COMMAND_SCRIPT, str(outputDirectory), str(specPath)])
    assert returnCode == REBUILT_EXIT_CODE


INTERNAL_IMPLEMENTATION_TEMPLATE = """
from genie_test_api.v1 import internal
from genie_test_api.v1 import resources


class Implementation(internal.GenieTestApiV1Internal):
    async def ping_v1(self) -> None:
        return None

    async def get_member_v1(self, {parameterName}: str) -> resources.MemberV1:
        raise NotImplementedError
"""


@pytest.mark.parametrize(('parameterName', 'isValid'), [('memberId', True), ('id', False)])
def test_type_checkers_reject_implementations_that_rename_parameters(parameterName: str, isValid: bool, tmp_path: pathlib.Path) -> None:
    _render(
        specYaml="""
resources:
  - singleName: Member
    collectionName: Members
    attributes:
      - name: member-id
        type: String
        isPrimary: true
    transitions:
      - action: GET
transitions:
  - action: PING
""",
        outputDirectory=tmp_path,
    )
    implementationPath = tmp_path / 'out' / 'implementation.py'
    implementationPath.write_text(INTERNAL_IMPLEMENTATION_TEMPLATE.format(parameterName=parameterName))
    result = subprocess.run([sys.executable, '-m', 'ty', 'check', '--output-format', 'concise', '--python', sys.executable, '--extra-search-path', str(implementationPath.parent), str(implementationPath)], cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
    report = result.stdout + result.stderr
    assert (result.returncode == 0) == isValid, report
    if not isValid:
        assert 'error[incompatible-method-override] Invalid override of method `get_member_v1`' in report
