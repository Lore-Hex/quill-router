from __future__ import annotations

import copy
import json
import sys
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.dashboard import PUBLIC_PAGES

# The rule of the storage, wherever the page speaks of deletion: an age at which
# something may be deleted, and no time at which it is.
ELIGIBLE = (
    "becomes eligible for automatic deletion 30 days after it was written, and storage "
    "deletes it at some time after that."
)


def _page(client: TestClient) -> BeautifulSoup:
    """What a reader sees of the page."""
    response = client.get("/docs/batch")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    for node in soup.select("script, style"):
        node.decompose()
    return soup


def _words(node) -> str:
    return " ".join(node.get_text().split())


def _card(section, label: str):
    for card in section.select(".marketing-card"):
        card_label = card.find(class_="card-label")
        if card_label is not None and card_label.get_text().strip() == label:
            return card
    raise AssertionError(f"no {label} card")


def _card_titled(soup, title: str):
    for card in soup.select(".marketing-card"):
        heading = card.find("h3")
        if heading is not None and heading.get_text().strip() == title:
            return card
    raise AssertionError(f"no card titled {title}")


def _section(soup, heading: str):
    """The section with this heading of its own."""
    for section in soup.find_all("section"):
        found = section.find("h2")
        if found is not None and _words(found) == heading:
            return section
    raise AssertionError(f"no section titled {heading}")


def _text(node) -> list[str]:
    """Its headings, paragraphs and list entries, each whole."""
    return [_words(part) for part in node.select("h2, h3, p, li")]


def _run_example(soup, title: str, monkeypatch: pytest.MonkeyPatch, **modules: Any) -> None:
    """Runs the code under this title as it stands, with these modules in the
    place of the ones that it imports."""
    [code] = [
        terminal.find("pre").get_text()
        for terminal in soup.select(".copy-terminal")
        if _words(terminal.select_one(".code-head span")) == title
    ]
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "sk-tr-reader")
    exec(compile(code, title, "exec"), {"__name__": "__main__"})  # noqa: S102


def _answered(text: str) -> dict[str, Any]:
    """One result of a batch, as the gateway gives it for an item that succeeded."""
    return {
        "custom_id": "summary-001",
        "response": {
            "status_code": 200,
            "request_id": "req-1",
            "body": {"choices": [{"message": {"role": "assistant", "content": text}}]},
        },
        "error": None,
    }


# The model of the unsealed example, and that of the sealed one. A confidential
# provider has to have the second: the gateway asks for one when a request of a
# sealed batch sets no privacy level.
MODEL = "deepseek/deepseek-v4-flash"
SEALED_MODEL = "meta-llama/llama-3.3-70b-instruct"
ONE_REQUEST = [
    {
        "custom_id": "summary-001",
        "body": {
            "messages": [{"role": "user", "content": "Reply exactly PONG"}],
            "max_tokens": 64,
        },
    }
]


def test_batch_docs_publish_drop_in_contract(client: TestClient) -> None:
    response = client.get("/docs/batch")

    assert response.status_code == 200
    assert "OpenRouter-Compatible Batch API Quickstart" in response.text
    assert '<link rel="canonical" href="https://trustedrouter.com/docs/batch">' in response.text
    assert "This model is only available through the Batch API." in response.text
    assert "Does TrustedRouter support the OpenRouter Batch API?" in response.text
    contract = _section(_page(client), "Drop-in contract for unsealed batches")
    assert [_words(title) for title in contract.select("h3")] == [
        "POST /api/beta/batches",
        "GET /api/beta/batches/{id}",
        "Response or error per item",
    ]
    endpoints = _section(_page(client), "Four supported batch endpoints.")
    assert [_words(entry) for entry in endpoints.select("li")] == [
        "/v1/chat/completions",
        "/v1/responses",
        "/v1/messages",
        "/v1/embeddings",
    ]
    assert [_words(entry) for entry in endpoints.select("p")] == [
        "Streaming is not available inside a batch. Embedding batches accept text, text arrays, "
        "token arrays, and arrays of token arrays. input_type, multimodal embedding inputs, and "
        "provider preferences are rejected before the job is created. The one exception is "
        "provider.min_privacy, which a request of a sealed embedding batch may set."
    ]
    assert "Keep endpoint and model before requests" in response.text
    assert "Use the provider's real Batch API" in response.text


@pytest.mark.parametrize("ending", ["completed", "failed", "expired", "cancelled"])
def test_batch_docs_unsealed_example_creates_polls_and_prints(
    ending: str,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    batches = "https://api.trustedrouter.com/api/beta/batches"
    headers = {"Authorization": "Bearer sk-tr-reader", "Content-Type": "application/json"}
    batch_id = f"batch_{ending}"
    results = [_answered("PONG")] if ending == "completed" else None
    printed = f"{results}\n"  # as it is before the example has it

    class Response:
        """Its body is the batch as it was when this was answered."""

        def __init__(self, status: str) -> None:
            self.checked = False
            self.body = {"id": batch_id, "status": status, "results": None}
            if status == ending:
                self.body["results"] = results

        def raise_for_status(self) -> None:
            self.checked = True

        def json(self) -> dict[str, Any]:
            assert self.checked
            return copy.deepcopy(self.body)  # each reading is parsed anew

    created: list[Response] = []
    polled = iter([Response("in_progress"), Response(ending)])

    def post(url: str, *, headers: Any, json: Any, timeout: int) -> Response:
        assert (url, headers, timeout) == (batches, sent_headers, 30) and not created
        # The gateway takes the two clear members before the requests alone.
        assert list(json) == ["endpoint", "model", "requests"]
        assert (json["endpoint"], json["model"]) == ("/v1/chat/completions", MODEL)
        assert json["requests"] == ONE_REQUEST
        created.append(Response("validating"))
        return created[0]

    def get(url: str, *, headers: Any, timeout: int) -> Response:
        assert (url, headers, timeout) == (f"{batches}/{batch_id}", sent_headers, 30) and created
        response = next(polled, None)
        assert response is not None, "it polls on after the batch ended"
        return response

    sent_headers, waited = headers, []
    monkeypatch.setattr(time, "sleep", waited.append)
    soup = _page(client)
    _run_example(
        soup, "Create and poll, unsealed", monkeypatch, requests=SimpleNamespace(post=post, get=get)
    )
    assert next(polled, None) is None and waited == [5, 5]
    assert capsys.readouterr().out == printed


def test_batch_docs_unsealed_request_format_is_a_create(client: TestClient) -> None:
    [shown] = [
        terminal.find("pre").get_text()
        for terminal in _page(client).select(".copy-terminal")
        if _words(terminal.select_one(".code-head span")) == "Unsealed request format"
    ]
    request = json.loads(shown)
    assert list(request) == ["endpoint", "model", "requests"]
    assert request["endpoint"] == "/v1/responses"
    assert request["model"] == "your/model"
    assert request["requests"] == [
        {
            "custom_id": "task-001",
            "body": {"input": "Summarize this text.", "max_output_tokens": 300},
        }
    ]


def test_batch_docs_label_the_unsealed_example(client: TestClient) -> None:
    soup = _page(client)
    opening = _section(soup, "Submit many requests. Poll one batch.")
    assert (
        "A batch sent this way is unsealed: your client sends it over TLS, and the attested "
        "gateway encrypts prompts and outputs before storing them. For end-to-end encrypted "
        "batches, see Sealed batches."
    ) in _words(opening)
    assert opening.find("a", href="#sealed-batches") is not None
    assert "Use the unsealed create-and-poll example above:" in _words(soup)
    # The answers are encrypted to the reader's key in a sealed batch alone.
    for path in ("/docs/batch", "/docs", "/docs/llms-full.txt"):
        assert "encrypted results" not in client.get(path).text


def test_batch_docs_disclose_encrypted_retention_boundary(client: TestClient) -> None:
    retention = _words(_section(_page(client), "Encrypted job state. No plaintext storage."))

    assert "opts into temporary encrypted storage" in retention
    assert f"Each stored part of a batch {ELIGIBLE}" in retention
    assert "Strict EU data-residency batch execution is not included" in retention
    assert "do not receive plaintext batch content" in retention
    assert "depends on GCP KMS, Cloud Storage, and the project's IAM administration" in retention
    assert "not the same zero-retention property" in retention
    assert (
        "that provider receives and temporarily retains plaintext input for up to 26 hours and "
        "provider results for up to 6 hours after availability"
    ) in retention
    assert "never used for privacy-constrained aliases" in retention
    # Nothing is deleted at 30 days, on the page or in what search engines read.
    assert "deleted after 30 days" not in client.get("/docs/batch").text


def test_batch_docs_offer_the_native_discount_for_unsealed_batches_only(
    client: TestClient,
) -> None:
    soup = _page(client)
    opening = _section(soup, "Submit many requests. Poll one batch.")
    assert _words(opening.find_all("p")[1]) == (
        "Outside Pool, batch items use the same attested authorization, routing, fallback, and "
        "integer billing as ordinary inference. When native execution is enabled for an unsealed "
        "batch on an eligible direct route, TrustedRouter uses that provider's Batch API and applies "
        "its published discount."
    )

    offer = _section(soup, "Use the provider's real Batch API.")
    eyebrow = offer.find(class_="eyebrow")
    assert eyebrow is not None and _words(eyebrow) == "Native discounts, unsealed batches only"
    assert (
        "When native execution is enabled, the attested gateway uploads eligible unsealed OpenAI "
        "and Parasail chat or embedding jobs on direct routes to that provider's native "
        "asynchronous Batch API, as a file. You upload nothing yourself. Both currently publish a "
        "50% discount"
    ) in _words(offer)

    assert _text(_card_titled(soup, "No silent privacy downgrade"))[1:] == [
        "Native provider Batch APIs retain prompt and output content. Outside Pool, TrustedRouter "
        "therefore keeps sealed, ZDR, E2E, confidential, EU, BYOK, custom, orchestration, and "
        "Broadcast-enabled jobs on the ordinary enclave-managed path. Pool never uses a provider's "
        "native Batch API."
    ]
    assert _text(_card_titled(soup, "Native discount eligibility"))[1:] == [
        "Eligible unsealed OpenAI and Parasail batches receive the provider's published 50% "
        "discount when native execution is enabled. A sealed batch never does. Outside Pool, managed "
        "fallback and providers without a verified native discount use normal route pricing. Read "
        "returned usage instead of assuming every item was discounted."
    ]


def test_batch_docs_say_what_execution_and_the_limits_are(client: TestClient) -> None:
    soup = _page(client)
    for title, said in {
        "Resuming after a restart": [
            "In a managed batch, each item has a deterministic idempotency key. Workers can resume "
            "from stored checkpoints if they still have the keys they need. In a sealed batch, an "
            "item whose answer was not stored may run again. TrustedRouter charges it at most once, "
            "even then. With your own provider key, your provider may bill each run. In an unsealed "
            "batch, such an item can end with the error code idempotency_replay instead, and it may "
            "already have been charged. To run it again, send it in a new batch. That is a new "
            "request and may incur a separate charge."
        ],
        "Regional lease safety": [
            "Workers claim jobs with generation-checked leases. One region at a time holds a job's "
            "lease, and another region can recover an abandoned job. A request already sent to a "
            "provider can still run there after the lease was lost."
        ],
        "Partial results": [
            "A failed item gets its own error, and the other items keep their results. If the "
            "gateway gives up an unfinished sealed batch, it serves no partial results, even for "
            "items that succeeded."
        ],
        "Current beta limits": [
            "The managed batch window is 24 hours. No item of a sealed managed batch starts after "
            "it, but the items already running can take up to an hour more. If your wait ends "
            "first, open the job file and wait again",
            "For Pool orders, pool.finish_within sets how long to wait for a match",
            "10 MiB create request limit",
            "50,000 requests per batch",
            "64 MiB response limit per item",
            "Unique custom_id values, up to 256 bytes",
            "No list, cancel, or file-upload endpoints",
        ],
    }.items():
        assert _text(_card_titled(soup, title)) == [title, *said]


def test_batch_docs_are_discoverable(client: TestClient) -> None:
    assert 'href="/docs/batch"' in client.get("/docs").text
    assert 'href="/docs/batch"' in client.get("/security").text
    assert "/docs/batch" in client.get("/llms.txt").text
    assert "/docs/batch" in client.get("/docs/llms.txt").text
    assert "/docs/batch" in client.get("/docs/llms-full.txt").text
    assert "<loc>https://trustedrouter.com/docs/batch</loc>" in client.get("/sitemap-core.xml").text


def test_who_can_see_your_data_tells_sealed_batches_from_unsealed_ones(client: TestClient) -> None:
    response = client.get("/who-can-see-your-data")
    assert response.status_code == 200
    section = _section(
        BeautifulSoup(response.text, "html.parser"), "Batch has a different retention boundary"
    )
    assert [_words(entry) for entry in section.select("p")][:2] == [
        "Batch is opt-in and retains encrypted artifacts. Each stored part becomes eligible for "
        "automatic deletion 30 days after it was written. Batch does not have the same "
        "zero-retention property as ordinary inference. For an unsealed batch, the storage "
        "boundary depends on GCP KMS, Cloud Storage, and the project's IAM administration.",
        "A sealed batch is end-to-end encrypted. The Python, JavaScript, Go, Java, Rust, or Swift "
        "SDK encrypts each request on your machine, a confidential provider runs it by default, "
        "and each answer comes back encrypted to your key. No cloud key service can release its "
        "keys. A request can allow other providers. If it goes to one that is not confidential, "
        "that provider sees the request and its answer, and TrustedRouter may be able to see them "
        "through its account with that provider.",
    ]


def test_the_docs_index_and_the_page_descriptions_name_encrypted_batches(client: TestClient) -> None:
    index = client.get("/docs").text
    assert (
        "Submit OpenRouter-compatible inline batches through the attested gateway, or send "
        "end-to-end encrypted batches with an SDK."
    ) in index
    assert "limits, encrypted retention, and end-to-end encrypted batches" in index
    page = client.get("/docs/batch").text
    assert "TrustedRouter gateway, or send end-to-end encrypted batches with an SDK." in page
    assert "Submit inline batches and poll their results, or send end-to-end encrypted batches." in page


def test_public_privacy_and_legal_pages_scope_batch_retention(client: TestClient) -> None:
    security = client.get("/security")
    assert security.status_code == 200
    assert "Ordinary synchronous and streaming inference does not retain it" in (security.text)
    assert "opt-in Batch API" in security.text
    assert "temporarily retains enclave-encrypted artifacts for up to 30 days" in security.text
    assert "Batch requests use temporary encrypted storage" in security.text

    privacy = client.get("/privacy")
    assert privacy.status_code == 200
    assert "Submitting a Batch request is an explicit instruction" in privacy.text
    assert "scheduled for deletion after 30 days" in privacy.text

    legal = client.get("/legal")
    assert "not covered by the default zero-retention posture" in legal.text
    assert "approved its encrypted 30-day retention boundary in writing" in legal.text

    dpa = client.get("/legal/dpa")
    assert "Batch instruction" in dpa.text
    assert "excluded from the default zero-retention commitment" in dpa.text
    assert "plaintext input for up to 26 hours" in dpa.text
    assert "provider results for up to 6 hours" in dpa.text
    assert "blocked for ZDR, E2E/confidential, regional, and BYOK routes" in dpa.text

    subprocessors = client.get("/legal/subprocessors")
    assert "provider-native Batch may temporarily retain plaintext input" in subprocessors.text
    assert "provider results for up to 6 hours" in subprocessors.text

    baa = client.get("/legal/baa")
    assert "signed BAA amendment" in baa.text
    assert "do not use Batch unless a signed amendment expressly permits it" in baa.text


@pytest.mark.parametrize(
    "answer",
    [
        {"response": _answered("PONG")["response"], "error": None},
        {"response": None, "error": {"code": "batch_item_not_run", "message": "It did not run."}},
    ],
)
def test_batch_docs_sealed_example_creates_waits_reads_and_opens(
    answer: dict[str, Any],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    did: list[object] = []
    # What is printed has to come from the result, so its id is not the request's here.
    printed = f"the-result-s-own-id {answer['response']} {answer['error']}\n"

    class Job:
        def wait(self, *, timeout: float) -> SimpleNamespace:
            did.append(("wait", timeout))
            return SimpleNamespace(status="completed", ended=True, summary=SimpleNamespace(count=1))

        def results(self) -> Iterator[SimpleNamespace]:
            did.append("results")
            yield SimpleNamespace(custom_id="the-result-s-own-id", **copy.deepcopy(answer))

    class Batches:
        def create(self, *, endpoint: str, model: str, requests: Any, job_file: str) -> Job:
            assert (endpoint, model) == ("/v1/chat/completions", SEALED_MODEL)
            assert requests == ONE_REQUEST
            did.append(("create", job_file))
            return Job()

        def open(self, job_file: str) -> Job:
            did.append(("open", job_file))
            return Job()

    class Client:
        def __init__(self, *, api_key: str) -> None:
            assert api_key == "sk-tr-reader"
            self.batches = Batches()

        def __enter__(self) -> Client:
            did.append("enter")
            return self

        def __exit__(self, *_: object) -> None:
            did.append("exit")

    soup = _page(client)
    _run_example(
        soup, "Seal, wait, and read", monkeypatch, trustedrouter=SimpleNamespace(TrustedRouter=Client)
    )
    # A sealed batch can take a little over 25 hours (see "Current beta limits").
    # The file that the create wrote is the one that is opened later.
    assert did == [
        "enter",
        ("create", "summary.sealed.json"),
        ("wait", 26 * 3600),
        "results",
        ("open", "summary.sealed.json"),
        "exit",
    ]
    assert capsys.readouterr().out == printed
    assert "# The job file opens the answers. Keep it safe." in soup.find(id="sealed-batches").text


# The section on sealed batches as a reader sees it, whole: what is claimed and what is
# promised. A clause that is right in one place can be wrong in another, or without the
# one beside it, so a change here is a change of the promise. The owner decided that the
# page calls them end-to-end encrypted without a qualification. That is so because a
# request that sets no privacy level goes to confidential providers only.
SEALED_INTRODUCTION = [
    "End-to-end encrypted, from your machine and back.",
    "Sealed batches are end-to-end encrypted. The Python SDK encrypts each request on your machine. "
    "The attested gateway sends it, encrypted, to a confidential provider, which runs the model on "
    "verified hardware and keeps nothing. Each answer, including errors, comes back encrypted to "
    "your result key.",
    "Before it encrypts anything, the SDK checks the gateway's attestation against the signed public "
    "list of releases. That shows a gateway running a listed release held the private sealing key "
    "when the attestation was issued. The SDK also checks signed evidence that the gateway accepted "
    "the batch, usually a receipt. Before it opens any answer, it checks the batch's signed final "
    "summary and every answer's signature, and it opens nothing that does not verify. While a batch "
    "runs, the gateway does not sign its live status or the counts of completed and failed items.",
    "Nobody can read a sealed batch without first publishing a release of the gateway that does it, "
    "and every release is published and can be checked. Unsealed batches are protected at rest as "
    "described above, but they are not sealed.",
    "Sealed batches have their own request format, so create and read them with the Python SDK, as "
    "in the example, or with the JavaScript (0.13.0 or later), Go (0.9.0 or later), Java (0.5.0 or "
    "later), Rust (0.6.0 or later), or Swift (0.10.0 or later, on Apple platforms) SDK. To fetch "
    "the answers you need the job file that your SDK writes and the API key that created the "
    "batch, so if you lose the file, you lose the answers. By default the file also holds the "
    "private key that opens them: anyone with the file can decrypt them, so keep it where your "
    "secrets live. It also lists your custom ids in plain text, unless you leave them out (in "
    "Python, keep_custom_ids=False). If you supply your own result key (in Python, result_key), "
    "the file does not hold its private half; whoever has that half can decrypt the answers.",
]
SEALED_CARDS = {
    "Providers": [
        "Confidential providers by default",
        "By default, each request goes to a confidential provider. It runs the model on verified "
        "hardware, takes the request encrypted end to end, and keeps nothing. The model list shows "
        "which models have one. If none of them can run a request's model, its answer is an error, "
        "and nothing is charged for it.",
        'To allow other providers, set provider.min_privacy in the request\'s body: "zdr" for any '
        'that keeps nothing, "open" for any at all. The request\'s other routing preferences still '
        "apply. If a request goes to a provider that is not confidential, that provider sees the "
        "request and its answer, and TrustedRouter may be able to see them through its account with "
        "that provider. An encrypted Pool order takes no provider preferences. It always runs on "
        "confidential routes.",
        "For now, Privatemode gets no encrypted request, and NEAR AI gets none for GLM 5.3 Flash. If "
        "these exclusions leave no eligible provider for a request outside Pool, its answer is an "
        "error with the code sealed_route_unavailable, and nothing is charged for it.",
        "Details that stay visible include the batch id, the sealing key's id, a hash or tag that "
        "identifies the owning API key, the endpoint, the batch's status and timing, the number and "
        "size of its requests and which have answers, the model and fallback models, the provider "
        "chosen, routing preferences, service tier, parameter names, input types, token estimates "
        "and counts, and costs.",
    ],
    "Routes": [
        "Managed execution, or Pool",
        "With a pool block, a sealed batch is an encrypted Pool order. Pool's rules and prices then "
        "take the place of the first three points below.",
        "The four endpoints above, under their usual batch rules: routing preferences, fallback "
        "models, and privacy floors where the endpoint accepts them",
        "Always the gateway's managed path at normal route prices. A discounted batch run through a "
        "provider's own Batch API is never sealed",
        "No orchestration models or tools, such as Fusion, advisors, subagents, and Polyphemus, and "
        "no web search. A create that names such a model gets 400 sealed_model_unavailable; an item "
        "that asks for one fails and is not charged",
        "Tags, user, session, trace, and metadata are not sent to the control plane, so they do not "
        "appear in activity. Broadcast destinations receive nothing from a sealed item",
        "The 10 MiB create limit counts the whole sealed body. Base64 makes each ciphertext about a "
        "third larger, and the batch header and each item add overhead",
    ],
    "Retention": [
        "Readable for 28 days, or 25 for Pool orders",
        "A finished sealed batch can be read for 28 days from the end time in its signed summary, "
        "and an encrypted Pool order for 25. After that, a read answers 410 batch_expired while the "
        "summary is still stored. Once the summary is gone, neither results nor status are "
        "guaranteed, and even a 410 sealing_key_lost no longer shows that the batch never finished. "
        "Each stored part of the "
        f"batch {ELIGIBLE} The gateway normally removes the sealed requests sooner, after it writes "
        "the signed summary; if it cannot, they stay until storage deletes them. Billing records "
        "are kept separately. There is no way yet to delete a sealed batch sooner.",
    ],
    "Key loss": [
        "When a sealing key is lost",
        "Only running gateways hold private sealing keys. When a release is taken off the signed "
        "list, a gateway that already holds a key keeps it until the key expires. A key is lost when "
        "every gateway holding it stops and no hand-off to another gateway can complete, or when its "
        "holders can no longer report that they hold it. The gateway treats a key as lost no sooner than two hours "
        "after the last report, and it may give up a batch later than that. If it gives up your "
        "unfinished batch, a read answers 410 sealing_key_lost while the loss record is stored and "
        "there is no signed final summary. You get no answers, even for items that finished. If a "
        "signed final summary is written later, the batch can be read as usual. If the key is gone "
        "but the loss cannot be confirmed, the unfinished batch stays unavailable until storage "
        "deletes it. To replace a lost batch, seal the requests again and submit a new batch.",
        "Charges are given back on request, as credit to the workspace that paid them. An encrypted "
        "Pool order has its own cases, its own time limit, and its own way to ask.",
        "The rules and steps below are for sealed batches without a pool block. There are two cases: "
        "every charge for a batch given up with its key, and the charge for an item whose answer is "
        "an error although it was charged, as can happen with batch_item_not_run. What comes back is "
        "what the batch took from the workspace's credits. For an item that ran on your own provider "
        "key, that is TrustedRouter's fee, if there was one.",
        "The workspace's owner asks support, signed in, under Billing and credits. Name the "
        "workspace, and settle everything about one batch in one request. Ask soon: the records of "
        "an item's charge can be deleted from 30 days after it was charged. Never send the job "
        "file, a key, or any content.",
        # What the person who gives the charges back needs (docs/runbook.md,
        # "Sealed batch compensation").
        "For a batch given up with its key, read it again an hour or more after the first 410 "
        "sealing_key_lost, and within 28 days after you created it. If the answer is the same, send "
        "the batch id and the number of its requests. If you do not know the number, or it is too "
        "late for the second read, ask anyway",
        "For items, send the batch id and the index of every item whose answer is an error, as the "
        "SDK reports it, counting from zero. Support looks up which of them were charged, and "
        "agrees an amount with you if its records no longer show that. A custom_id will not do: it "
        "is sealed, so support cannot see it. If the list is too long for the form, say so and send "
        "it in your reply to support's answer",
        "If a sealed batch without a pool block is still unfinished more than 26 hours after you "
        "created it, ask support about its charges as well; it may still finish later.",
    ],
}


def test_batch_docs_say_what_a_sealed_batch_is_and_promises(client: TestClient) -> None:
    soup = _page(client)
    section = soup.find(id="sealed-batches")
    assert section is not None
    assert _words(section.find(class_="eyebrow")) == "Sealed batches"
    introduction = section.find(class_="marketing-copy")
    assert _text(introduction) == SEALED_INTRODUCTION
    assert {_words(link): link["href"] for link in introduction.find_all("a")} == {
        "Python SDK": "https://github.com/Lore-Hex/trusted-router-py",
        "can be checked": "https://trust.trustedrouter.com",
        "JavaScript": "https://github.com/Lore-Hex/trusted-router-js#encrypted-batches",
        "Go": "https://github.com/Lore-Hex/trusted-router-go#managed-encrypted-batches",
        "Java": "https://github.com/Lore-Hex/trusted-router-java#encrypted-batches",
        "Rust": "https://github.com/Lore-Hex/trusted-router-rust#encrypted-batches",
        "Swift": "https://github.com/Lore-Hex/trusted-router-swift#encrypted-batches",
    }
    cards = {
        _words(card.find(class_="card-label")): _text(card)
        for card in section.select(".marketing-card")
    }
    assert cards == SEALED_CARDS
    models = _card(section, "Providers").find("a", href="/models?filter=confidential")
    assert models is not None and _words(models) == "model list"
    # The claim stands once, and for sealed batches.
    assert _words(soup).count("Nobody can read") == 1
    assert _card(section, "Key loss").find("a", href="/support") is not None


def test_batch_docs_scope_cloud_kms_retention_to_unsealed_batches(client: TestClient) -> None:
    text = client.get("/docs/batch").text

    assert "granted access to an unsealed batch's ciphertext and its Cloud KMS envelope key" in text
    assert "For unsealed batches, this encrypted-retention boundary depends on GCP KMS" in text
    assert "Sealed batches do not rely on Cloud KMS" in text
    assert "keeps sealed, ZDR, E2E, confidential" in text
    assert "32 MiB" not in text


def test_batch_docs_scope_unsealed_only_statements(client: TestClient) -> None:
    soup = _page(client)

    poll = next(
        card
        for card in soup.select(".marketing-card")
        if "GET /api/beta/batches/{id}" in _words(card)
    )
    assert (
        "Poll with the same API key. A completed unsealed batch returns results inline in original "
        "request order."
    ) in _words(poll)
    assert poll.find("a", href="#sealed-batches") is not None
    assert (
        "Poll the returned batch ID with the same API key until it reaches a terminal status, then "
        "inspect each item's response or error."
    ) in _words(soup.find("section", attrs={"aria-label": "Batch-only model error"}))
    assert "A completed batch returns results inline" not in _words(soup)

    # The answers as the page shows them, each whole: a clause that is right for
    # one kind of batch says something else without the word before it.
    panel = soup.find("section", attrs={"aria-label": "Frequently asked questions"})
    assert panel is not None
    faq = {_words(item.find("summary")): _words(item.find("p")) for item in panel.select("details")}
    assert faq == dict(PUBLIC_PAGES["docs/batch"].faq_items)
    assert faq["Does TrustedRouter support the OpenRouter Batch API?"] == (
        "Yes. Submit an inline request to POST /api/beta/batches, then poll GET "
        "/api/beta/batches/{id} with the same API key. Switch the hostname and API key in an "
        "existing compatible integration; no JSONL upload is required. An integration switched "
        "this way sends unsealed batches; sealed batches have their own request format, "
        "described under Sealed batches on this page."
    )
    assert faq["Are batches end-to-end encrypted?"] == (
        "Sealed batches are. The Python, JavaScript, Go, Java, Rust, or Swift SDK encrypts each "
        "request on your machine, a confidential provider runs it by default, and each answer comes "
        "back encrypted to your key. The Providers card on this page says how to allow other "
        "providers, and what they can see. A batch that you send as plain JSON is unsealed: it "
        "travels over TLS, and the attested gateway encrypts it before storing it."
    )
    assert faq["Which endpoints can I use in a batch?"] == (
        "Batch items support Chat Completions, Responses, Anthropic Messages, and Embeddings. "
        "Streaming, file uploads, listing, and cancellation are not supported by this beta."
    )
    assert faq["Does the Batch API retain prompts and outputs?"] == (
        "Batch is an opt-in encrypted-retention mode. An unsealed batch's artifacts are "
        "encrypted inside the attested gateway; a sealed batch is end-to-end encrypted, as "
        "described under Sealed batches on this page. "
        f"Each stored part of a batch {ELIGIBLE} Eligible provider-native execution, which is "
        "never sealed, has an additional provider retention boundary; review the retention and "
        "eligibility details on this page before submitting confidential content."
    )

    # Labels and sentences that hold only for unsealed batches.
    page = _words(soup)
    assert "Drop-in contract for unsealed batches" in page
    assert "Four supported batch endpoints." in page
    assert "Unsealed request format" in page
    assert "One batch format across four APIs" not in page
    assert "Wire shape" not in page
    kms = next(p for p in soup.find_all("p") if "do not rely on Cloud KMS" in _words(p))
    kms_link = kms.find("a", href="#sealed-batches")
    assert kms_link is not None and kms_link.get_text() == "Sealed batches"
    assert _words(kms).endswith("no cloud key service can release their keys. See Sealed batches.")
    assert "so workers can resume jobs and you can poll for results" in page
    assert (
        "For an unsealed batch, the attested gateway encrypts prompts and outputs before "
        "storing them."
    ) in page
    assert "per-artifact key" not in page
    assert "Exactly-once settlement" not in page
