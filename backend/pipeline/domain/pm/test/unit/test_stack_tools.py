import pytest
import json
from types import SimpleNamespace
from langchain_core.utils.function_calling import convert_to_openai_tool
from pipeline.domain.pm.nodes import stack_crawling as sc


@pytest.fixture(autouse=True)
def mock_model(monkeypatch):
    class Model:
        def bind_tools(self, tools):
            assert {t.name for t in tools} == {t.name for t in sc.STACK_TOOLS}
            return self
        def invoke(self, messages):
            inputs = json.loads(messages[-1].content)
            calls = []
            for item in inputs:
                target, query = item['target'], item['query']
                if target in {'npm', 'pypi'}:
                    name, args = f'lookup_{target}_package', {'package_name': query}
                elif '/' in query:
                    owner, repo = query.split('/')
                    name, args = 'get_github_repository', {'owner': owner, 'repo': repo}
                else:
                    name, args = 'search_github_repositories', {'query': query}
                calls.append({'name': name, 'args': args, 'id': str(len(calls))})
            return SimpleNamespace(tool_calls=calls, invalid_tool_calls=[], usage_metadata={})
    # raising=False lets these tests also run against the pre-tool-calling version.
    monkeypatch.setattr(sc, 'get_llm', lambda *a, **kw: Model(), raising=False)


@pytest.mark.parametrize('calls', [
    [],
    [{'name': 'shell', 'args': {}, 'id': '1'}],
    [{'name': 'lookup_npm_package', 'args': {'package_name': 'other'}, 'id': '1'}],
    [{'name': 'lookup_npm_package', 'args': {'package_name': 'react'}, 'id': str(i)} for i in range(11)],
])
def test_invalid_model_calls_never_execute(monkeypatch, calls):
    model = SimpleNamespace(invoke=lambda messages: SimpleNamespace(
        tool_calls=calls, invalid_tool_calls=[], usage_metadata={}))
    monkeypatch.setattr(sc, 'get_llm', lambda *a, **kw: SimpleNamespace(bind_tools=lambda tools: model), raising=False)
    def forbidden(*args, **kwargs):
        pytest.fail('unauthorized tool call reached network')
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', forbidden)
    result = sc.stack_crawling_node({'next_crawler_inputs': [{'target': 'npm', 'query': 'react'}]})
    assert result['error']


def test_tool_schemas():
    assert {t.name for t in sc.STACK_TOOLS} == {
        'lookup_npm_package', 'lookup_pypi_package',
        'search_github_repositories', 'get_github_repository',
    }
    for t in sc.STACK_TOOLS:
        schema = convert_to_openai_tool(t)['function']
        assert schema['description']
        assert schema['parameters']['required']


def test_target_and_scoped_package(monkeypatch):
    urls = []
    def fetch(self, url, max_retries=3):
        urls.append(url)
        return {'name': '@scope/pkg', 'version': '1.0', 'license': 'MIT'}
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', fetch)
    result = sc.stack_crawling_node({'next_crawler_inputs': [
        {'target': 'npm', 'query': '@scope/pkg'}]})
    assert urls == ['https://registry.npmjs.org/%40scope%2Fpkg/latest']
    assert result['stack_crawler_output']['results'][0]['name'] == '@scope/pkg'


@pytest.mark.parametrize('target,query', [
    ('npm', '../../etc/passwd'), ('npm', 'react?redirect=x'),
    ('npm', 'a' * 129), ('shell', 'react'), ('pypi', '@scope/pkg'),
])
def test_invalid_input_no_network(monkeypatch, target, query):
    def forbidden(*args, **kwargs):
        pytest.fail('invalid input reached network')
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', forbidden)
    result = sc.stack_crawling_node({'next_crawler_inputs': [
        {'target': target, 'query': query}]})
    assert result['stack_crawler_output']['status'] == 'Error'
    assert result['error']


def test_tool_validation_before_network():
    with pytest.raises(ValueError):
        sc.lookup_npm_package.invoke({'package_name': '../../passwd'})


def test_batch_validation_precedes_all_requests(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('partially valid batch reached network')
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', forbidden)
    result = sc.stack_crawling_node({'next_crawler_inputs': [
        {'target': 'npm', 'query': 'react'}, {'target': 'shell', 'query': 'x'}]})
    assert result['error']


def test_pypi_lookup(monkeypatch):
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry',
        lambda self, url: {'info': {'name': 'httpx', 'version': '1', 'license': 'BSD'}})
    result = sc.lookup_pypi_package.invoke({'package_name': 'httpx'})
    assert result['status'] == 'success'
    assert result['results'][0]['source_type'] == 'pypi'


def test_not_found(monkeypatch):
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', lambda self, url: None)
    assert sc.lookup_npm_package.invoke({'package_name': 'missing'}) == {
        'status': 'not_found', 'results': []}


def test_github_search(monkeypatch):
    urls = []
    def fetch(self, url, max_retries=3):
        urls.append(url)
        if '/search/' in url:
            return {'items': [{'full_name': 'owner/repo'}]}
        return {'name': 'repo'}
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', fetch)
    result = sc.search_github_repositories.invoke({'query': 'state management'})
    assert 'q=state%20management&' in urls[0]
    assert urls[1] == 'https://api.github.com/repos/owner/repo'
    assert result['status'] == 'success'


def test_github_direct_lookup(monkeypatch):
    urls = []
    def fetch(self, url, max_retries=3):
        urls.append(url)
        return {'name': 'repo', 'html_url': 'https://github.com/owner/repo'}
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', fetch)
    result = sc.get_github_repository.invoke({'owner': 'owner', 'repo': 'repo'})
    assert urls == ['https://api.github.com/repos/owner/repo']
    assert result['status'] == 'success'


def test_fetch_error_is_not_success(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('request failed')
    monkeypatch.setattr(sc.SafeStackClient, 'fetch_with_retry', fail)
    result = sc.stack_crawling_node({'next_crawler_inputs': [
        {'target': 'pypi', 'query': 'httpx'}]})
    assert result['stack_crawler_output']['status'] == 'Error'
    assert result['error']


def test_token_is_only_sent_to_github(monkeypatch):
    requests = []
    class Client:
        def __init__(self, headers, timeout):
            self.headers = headers
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def get(self, url):
            requests.append((url, self.headers))
            class Response:
                status_code = 200
                def json(self):
                    return {}
            return Response()
    monkeypatch.setattr(sc.httpx, 'Client', Client)
    client = sc.SafeStackClient('test-token')
    for url in ['https://registry.npmjs.org/react/latest',
                'https://pypi.org/pypi/httpx/json',
                'https://api.github.com/repos/owner/repo']:
        client.fetch_with_retry(url)
    assert 'Authorization' not in requests[0][1]
    assert 'Authorization' not in requests[1][1]
    assert requests[2][1]['Authorization'] == 'token test-token'
