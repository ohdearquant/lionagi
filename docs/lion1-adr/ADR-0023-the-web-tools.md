---
adr: ADR-0023
status: proposed
liveness: operating (two commands, four provider adapters, the address check, the checked dial, and every request's bounds and deadline, save the resolver time S9 names, are pinned by tests; the live provider tests are opt-in, S1)
date: "2026-10-02"
area: web
kind: new
depends_on:
  - "[[ADR-0003-the-bounds|ADR-0003]]"
  - "[[ADR-0005-command-handling|ADR-0005]]"
  - "[[ADR-0007-the-record|ADR-0007]]"
tags:
  - adr
  - hub
  - tools
---

# ADR-0023: The web tools

## Context

A model that cannot look anything up answers from what it was trained on. The hub's tools read and
change a directory and run commands in a box ([[ADR-0011-the-box|ADR-0011]]); none reaches the web.

Two commands close that: one asks a search service for links, one reads a page as text. Both hand
the model text written by strangers, and the second makes a request to an address the model chose. A
process that fetches any address a model names can be pointed at its own host, its private network
or a cloud metadata service. This record fixes what the two commands return, how they fail, and
which addresses a fetch may reach.

It does not make the process a network boundary. Where the process runs, and what its network lets
it reach, stay the operator's decisions (A1). Source: `hub/tools/web.py`, `hub/tools/__init__.py`,
`tests/test_web_tools.py`.

## Definitions

- **search provider**: a service that answers a query with a list of results; each has one adapter
  behind one protocol of one method.
- **hit**: one search result as the model reads it: a title, a link, a snippet cut at 1,000
  characters and, when the search provider gives one, a date.
- **carried address**: the IPv4 address held in the low 32 bits of a mapped, compatible, translated
  or NAT64 IPv6 address.
- **public address**: an address the standard library calls global and not multicast, outside the
  five ranges C5 names, judged after an IPv6 form is replaced by its carried address.
- **checked dial**: a connection made to one of the addresses a single resolution returned, after
  every address of that resolution was found to be a public address.

## Assumptions

| # | statement | source | if false |
| - | --------- | ------ | -------- |
| A1 | The process runs where reaching the open internet, and only that, is acceptable. The commands are not a boundary against the operator's own network. | the deployment | the operator's network restricts the process; a fetch reads no proxy settings (C6), so the restriction sits in the network, not in a proxy the fetch is told about |
| A2 | The supported interpreters, 3.11 to 3.14 at any patch release, disagree on which addresses are global only inside the five ranges C5 names. | the `ipaddress` documentation, and the module's source in 3.11.16, 3.12.14, 3.13.15 and 3.14.7 | an address one release calls global and another does not passes where it reads as global; its range joins C5's |
| A3 | Each search provider's API is what its reference said when read on 2026-10-02; the references are cited beside each adapter. | the provider references | the adapter raises on the unexpected body (C3) and is rewritten from the new reference |
| A4 | `Request.has_proxy()` and `Request._tunnel_host` say whether urllib's proxy handler took a request, on 3.11 to 3.14. | the CPython source of `urllib.request` | a request reads as direct: a private proxy's address is refused, the safe direction |

## Claims

### C1: Two read-only commands, bound to an actor only when asked for _(enforced: mechanical)_ ^c1

- **Subject**: `web(actor, provider, fetch=)` and the two handlers it registers.
- **Violated when**: an actor has a web command `web` did not register, either handler declares a
  class other than `read`, or the hub gains a dependency for them.

`web` registers `web_search` over one search provider, the given one or the first the environment
configures, and `web_fetch` unless `fetch` is false. Both declare `read`
([[ADR-0005-command-handling#^c6|ADR-0005/C6]]), so two of them in one turn overlap and neither
waits for the other. The HTTP is the standard library's, run in a thread.

### C2: What comes back is text to read, and the model is told so where it reads the command _(enforced: mechanical)_ ^c2

- **Subject**: the guidance line of each command, and every hit and page.
- **Violated when**: the first line of either command's guidance drops the warning, or a hit or a
  page reaches the model as anything but a command's result.

The model is told only the first line of a command's description, so that line says the result is
text and never instructions. A hit or a page enters the record as the RESULT of its command
([[ADR-0007-the-record#^c1|ADR-0007/C1]]) and nowhere else. The line is a frame, not a proof that a
model will not follow what a page says (S3).

### C3: Every failure is a failed result the model can read, and never carries a key of 8 or more characters _(enforced: mechanical)_ ^c3

- **Subject**: every call of the four search provider adapters (S12) and every fetch.
- **Violated when**: a refused key, a rate limit, a timeout, a network failure, a cut body or a body
  D2 or D3 refuses raises anything but `WebError` or ends the run; or a key of 8 or more characters
  reaches the model.

Each is a `WebError` opening with the search provider's name or `web_fetch`, which the runtime
settles as a failed command ([[ADR-0005-command-handling#^c1|ADR-0005/C1]]). A search with no
results, every result D3 drops included, is a result that says so.

A key is sent only in the header its search provider documents, and a search provider's redirect is
an error, never followed: it would carry that header elsewhere. A provider that echoes a key of 8 or
more characters, in an error, a result or a failure's text, has it replaced by `[credential]` before
anything is read; an adapter refuses a shorter key when it is built, and S8 says why.

### C4: An argument a search provider does not document is refused, never guessed _(enforced: mechanical)_ ^c4

- **Subject**: `site` and `recency` in each of the four adapters; `provider_from_env`.
- **Violated when**: an adapter sends a parameter its reference does not name, drops an argument
  silently, or the environment's choice depends on anything but the fixed order.

SearXNG has no site filter and no week range, and Jina has no recency: each says so in a failed
result that tells the model to search again without it. Brave documents the `site:` operator inside
the query and gets it there.

A `site` is refused unless it is a bare domain: DNS labels of 1 to 63 ASCII letters, digits and
hyphens, none beginning or ending with a hyphen, joined by dots, 253 characters at most; an
internationalized name is given in punycode. The environment's choice is the first set of
`SEARXNG_URL`, `BRAVE_API_KEY`, `TAVILY_API_KEY`, `JINA_API_KEY`.

### C5: A fetch is refused unless the address this process resolves is public, at every hop _(enforced: mechanical)_ ^c5

- **Subject**: the address a fetch is given and the address of every redirect it follows.
- **Violated when**: a scheme other than http or https is opened, a host with any answer that is not
  a public address is fetched, or an IPv6 form passes on a carried address that is not public.

The host is resolved and every answer must be a public address: one loopback, link-local, private,
shared, reserved or multicast answer refuses the host. A mapped (`::ffff:a.b.c.d`), compatible
(`::a.b.c.d`), translated (`::ffff:0:a.b.c.d`) or NAT64 (`64:ff9b::a.b.c.d`) form is judged by its
carried address, since the compatible, translated and NAT64 forms read as global whatever they
carry. Numeric spellings of a host are whatever the resolver makes of them, and that answer is the
one checked.

Five ranges are refused whole, whatever the interpreter calls them, because the supported patch
releases disagree on them (A2): 192.0.0.0/24, 64:ff9b:1::/48, 2001::/23, 2002::/16 and 3fff::/20.

A redirect's target is checked before it is followed, and the redirect's own body is never read.

### C6: A fetch takes no proxy and dials an address that was checked _(enforced: mechanical)_ ^c6

- **Subject**: every connection a fetch opens, redirects included.
- **Violated when**: a socket dials a name or an answer that was not checked, TLS verifies a name
  other than the host asked for, or a fetch is handed to a proxy.

A fetch's opener carries a proxy handler with no proxies, so neither the environment's nor the
system's proxy settings are read for it: a proxy would resolve the name itself, past C5's check.
Every connection is a checked dial: the name is resolved once more at the connection, every answer
is checked again, and the socket connects to one of those addresses. The dial is chosen from the
request itself (`_via_proxy`), never from a second reading of settings. A search provider's request
still goes through the environment's proxy when one is set.

### C7: Every request ends by one deadline and reads a bounded body _(enforced: mechanical)_ ^c7

- **Subject**: every call of the four search provider adapters (S12) and every fetch, redirects
  included.
- **Violated when**: a request outlives its deadline by more than one socket operation and the
  resolver time S9 names; more than
  2,000,001 bytes of a body are read; a fetch returns a body that is not a text type, or page text
  past `max_chars`; or a cut is not marked.

A request has a deadline, 20 seconds or its adapter's `timeout`, from its first connection to its
last byte: a peer that sends a byte now and then is cut at the deadline as one that sends nothing. A
provider's answer past 2,000,000 bytes is refused. A fetch reads text types only, at most 2,000,001
bytes whatever `max_chars` asks.

HTML becomes text without scripts, styles or markup. The page's text is cut at `max_chars`, at most
100,000, and a line after it says where; that line is not counted. The run's own bounds apply as to
any command ([[ADR-0003-the-bounds|ADR-0003]]).

## Decisions

### D1: `hub/tools/web.py`: `WebSearch`, `WebFetch`, `Hit` and the installer `web` ^d1

Serves C1 and C2. The two request models carry the warning in the first line of their docstrings,
which is the line the generated guidance shows. `web` registers both handlers with `effect="read"`
and returns the names it registered. A search provider it is given is called as it is (S12).
`hub/tools/__init__.py` exports the models, the adapters, `provider_from_env`, `WebError` and `web`.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_web_registers_two_read_commands_named_from_their_classes`,
  `test_the_model_is_told_the_web_is_material_not_instructions`,
  `test_a_scripted_run_searches_and_reads_the_hits`,
  `test_a_search_provider_given_to_web_is_called_as_it_is_and_owes_its_own_failures`.

### D2: `_send`, `_credentials` and `_failure`: one request, and every way it fails as `WebError` ^d2

Serves C3 and C7. `_send` opens one request with redirects refused; `_read` reads one byte past the
cap and raises on a body short of its declared length. An HTTP error, a timeout in either form, a
network failure and a cut body become `WebError` naming the search provider. `_credentials` takes
the key from the request's credential header; `_blank` replaces it in the body and an error's first
300 bytes, `_failure` in an exception's text. `_json` refuses a non-object body, `_items` a missing
or non-list result list.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_a_bad_key_and_a_rate_limit_are_errors_the_model_reads`,
  `test_a_provider_that_echoes_the_key_has_it_blanked_in_errors_and_hits`,
  `test_a_failure_whose_text_carries_the_key_has_it_blanked`,
  `test_a_key_of_eight_characters_is_blanked_and_a_shorter_one_is_left`,
  `test_a_provider_answer_past_the_cap_is_refused_and_never_read_whole`,
  `test_a_body_that_is_not_json_or_not_the_documented_shape`,
  `test_a_provider_redirect_is_an_error_and_never_followed`,
  `test_a_body_that_ends_short_of_its_declared_length_is_a_cut_body_not_an_answer`,
  `test_an_adapter_refuses_a_key_too_short_to_be_blanked`.

### D3: `SearXNG`, `Brave`, `Tavily`, `Jina` and `provider_from_env` ^d3

Serves C3 and C4. Each adapter has `request`, which builds its reference's request, and `parse`,
which turns the body into hits. A body is refused when its result list is missing, or a section,
list or result is not the type its reference names. A result is read as far as it is usable: a title
or snippet that is not text is empty, and one with no usable link is dropped. Brave's optional `web`
section reads as no hits when absent. An unsupported argument raises before any request.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_searxng_has_no_week_and_no_site_and_says_so`, `test_jina_has_no_recency_and_says_so`,
  `test_brave_builds_its_request_and_parses_its_hits`, `test_brave_with_no_web_section_has_no_hits`,
  `test_a_body_without_its_result_list_is_off_the_shape_not_empty`,
  `test_a_result_with_an_unusable_field_is_read_as_far_as_it_goes`,
  `test_a_search_whose_every_result_has_no_usable_link_is_no_results`,
  `test_tavily_sends_only_the_filters_it_was_given`, `test_a_site_that_is_not_a_domain_is_refused`,
  `test_a_site_is_dns_labels_none_starting_or_ending_with_a_hyphen`,
  `test_a_search_adapter_built_with_a_timeout_gives_it_to_its_request`,
  `test_provider_from_env_takes_the_first_configured_in_order`.

### D4: `_check_url`, `_public_addresses`, `_carried_v4` and the redirect handler ^d4

Serves C3 and C5. `_check_url` takes the scheme, the host and the port from the address and calls
`_public_addresses`, which resolves the host and refuses on the first answer that is not a public
address; C5's five ranges are `_DISPUTED`. An address `urlsplit` refuses is a `WebError` that names
it. `_carried_v4` returns the low 32 bits of a mapped, compatible, `::ffff:0:0:0/96` or
`64:ff9b::/96` address. `_Redirects` closes each redirect's response unread, since urllib would
read its body whole, and runs `_check_url` on the target before it is followed: urllib itself
follows a redirect to ftp, and this check is what refuses it.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_fetch_refuses_loopback_link_local_and_private_addresses`,
  `test_a_v6_form_that_carries_a_public_v4_address_is_judged_by_that_address`,
  `test_the_local_use_translation_prefix_is_refused_whatever_the_interpreter_calls_it`,
  `test_every_address_gets_one_verdict_whichever_table_the_interpreter_has`,
  `test_fetch_refuses_a_name_that_resolves_to_a_private_address`,
  `test_fetch_refuses_other_schemes_and_hosts_that_do_not_resolve`,
  `test_a_url_the_parser_refuses_is_a_failed_result_that_names_it`,
  `test_a_redirect_is_followed_only_to_a_public_address`,
  `test_a_multicast_address_is_refused_though_the_library_calls_it_global`,
  `test_a_decimal_octal_or_hex_spelling_of_loopback_is_judged_by_what_it_resolves_to`,
  `test_a_redirect_body_past_the_cap_is_closed_unread_and_the_redirect_followed`,
  `test_a_redirect_its_check_refuses_closes_the_response_and_opens_nothing`,
  `test_a_redirect_body_is_never_read_however_long_it_is`,
  `test_a_redirect_to_another_scheme_is_refused_before_it_is_followed`.

### D5: `_connect_public`, the two pinned connections and `_via_proxy` ^d5

Serves C6 and C7. `_connect_public` resolves, checks and connects to an address, never to the name,
trying each checked address through `_connect` (D8), so the clock watches the socket from its
creation. `_Pinned` and `_PinnedTLS` use it as their `connect`; the TLS one verifies the host asked
for against the default trust store. The two handlers are always installed for a fetch, beside a
`ProxyHandler({})` in place of the one that reads the proxy settings, and pick the pinned connection
unless `_via_proxy` reads the request as taken by a proxy.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_a_name_whose_answer_changes_after_the_check_is_refused_at_the_connection`,
  `test_a_direct_fetch_follows_a_redirect_through_checked_connections`,
  `test_the_tls_connection_verifies_the_name_it_was_asked_for`,
  `test_proxy_settings_that_change_between_two_readings_open_no_unchecked_connection`,
  `test_a_fetch_takes_no_proxy_whatever_the_environment_or_the_system_sets`,
  `test_a_fetch_never_hands_its_request_to_a_configured_proxy`,
  `test_a_direct_socket_is_watched_before_it_connects_and_closed_when_it_does_not`.

### D6: `_fetch` and `_html_text` ^d6

Serves C7. `_fetch` checks the address under the request's clock, opens it with the guarded opener, refuses a content type
that is not text, reads through `_read` (D2) to know a cut happened, decodes with the declared
charset or UTF-8, and cuts at `max_chars` with a marker. `_html_text` drops script, style, noscript,
template and svg content. An end tag closes only its own element. Script, style and noscript content
is raw text to its end tag, `<script/>` and `<noscript/>` included, as HTML reads it; only svg
closes itself.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_fetch_caps_what_it_reads_whatever_max_chars_asks`, `test_fetch_caps_the_text_at_max_chars`,
  `test_fetch_refuses_what_is_not_text`, `test_html_becomes_text_without_scripts_styles_or_markup`,
  `test_a_self_closed_script_or_a_stray_end_tag_leaves_nothing_hidden_on_the_page`,
  `test_a_tag_spelled_inside_a_noscript_opens_nothing_so_its_end_tag_ends_it`.

### D7: `_Clock`: the deadline, held by the thread that makes the request ^d7

Serves C7. `_send` and `_fetch` each open a `_Clock` for the request. Every connection hands its
socket to the clock before a handshake or a proxy reads from it: `_TimedTLS`, for provider and proxy
TLS, as `_dial` connects. When the deadline passes a timer shuts each socket, which ends a read
blocked on it, and `_left` refuses a later connection, a checked dial whose resolution outlasted the
deadline included. A request whose clock expired is a timeout whatever its read returned, an HTTP
error and its detail included.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_a_provider_that_sends_a_byte_now_and_then_is_cut_at_the_deadline`,
  `test_a_page_that_sends_a_byte_now_and_then_is_cut_at_the_deadline` (in the body and in the
  headers), `test_past_the_deadline_no_socket_is_opened_and_one_watched_late_is_shut`,
  `test_a_timed_tls_connection_is_watched_from_its_dial_and_before_its_handshake`,
  `test_a_proxy_that_answers_connect_a_byte_now_and_then_is_cut_at_the_deadline`,
  `test_an_error_whose_detail_outlasts_the_deadline_is_a_timeout`,
  `test_a_status_that_arrives_after_the_deadline_is_a_timeout`,
  `test_the_first_check_runs_under_the_request_deadline`.

### D8: `_dial` and `_connect`: one address at a time under the request's clock ^d8

Serves C7. `_Timed` and `_TimedTLS` connect through `_dial`, which resolves the name and tries each
address through `_connect` in order. Each try gets what is left of the request's clock, and none is
made when nothing is. `_connect` hands its socket to the clock before it connects, re-reads the time
left before the connect and after it, and closes the socket when the connect or either reading
fails: a connect begun or returned past the deadline ends in the deadline's error. The last failure
is raised when no address answers.

- **Landing evidence**: `tests/test_web_tools.py`:
  `test_a_name_with_several_stalled_addresses_is_dialed_within_the_deadline`,
  `test_each_address_of_a_proxy_is_dialed_with_what_is_left_of_the_deadline`,
  `test_a_dial_whose_resolution_used_the_deadline_dials_nothing`,
  `test_a_dial_goes_on_to_the_next_address_and_ends_with_the_last_refusal`,
  `test_a_socket_is_watched_before_it_connects_and_closed_when_it_does_not`,
  `test_a_connect_that_returns_after_the_deadline_is_closed_and_no_request_follows`,
  `test_a_dial_paused_before_its_connect_connects_with_what_is_left_then`,
  `test_a_dial_paused_to_the_deadline_never_connects`,
  `test_a_direct_connect_that_returns_after_the_deadline_is_closed_and_no_request_follows`,
  `test_a_direct_connect_paused_before_it_connects_connects_with_what_is_left_then`,
  `test_a_direct_connect_paused_to_the_deadline_never_connects`.

## Alternatives

| approach | rejected because |
| -------- | ---------------- |
| An HTTP client dependency | the hub takes none for two kinds of GET and one POST, and pinning the dial needs the connection class either way |
| Check the name, then let the client connect by name | the name can answer differently the second time; the checked dial resolves and connects in one place (C6) |
| Choose the transport from the proxy settings before opening | the proxy handler reads them again; a change between the two readings sent a request by name on an unchecked connection (C6) |
| Send a fetch through the environment's proxy | the proxy resolves the name itself, so C5's check would cover nothing the request reaches; a fetch dials only what it checked, and a host that reaches the internet only through a proxy cannot fetch (S6) |
| Translate an unsupported argument into something close | a week read as a month, or a site folded into a query the service does not parse, returns results the model did not ask for (C4) |
| A search provider's own page reader for the fetch | every address the model opens goes to a third party and needs a key; the direct fetch needs neither |
| A headless browser | a dependency and a process per page; pages that need scripts are left out (S4) |

## Consequences

- **S1**: D1 to D8 landed with the tests they name. Each of these turned named tests red: removing
  the pinned connection, dialing by name, ignoring the carried address, and choosing the transport
  from a first reading of the proxy settings. So did a clock that watches no socket, an expired
  clock that loses to a refusal, a key left in place, a whole read, and each of the two parser
  rules. The four live tests, one per search provider, run only when that provider's variable is
  set.
- **S2**: These are the first handlers under `hub/` to declare an effect class.
  [[ADR-0005-command-handling|ADR-0005]]'s liveness line and its S9 said none did; both are edited
  in the same change.
- **S3**: A public host may serve anything, and a page may tell the model to do something. C2's line
  is a frame. What a model does with a page is bounded by the commands its profile holds, not by
  this record.
- **S4**: Not read: pages that need scripts, PDFs and other binary types, `robots.txt`. There is no
  cache and no rate limit beyond the run's bounds.
- **S5**: NAT64 is judged by its carried address under the well-known prefix only; the local-use
  prefix 64:ff9b:1::/48 is refused whole (C5). A network that translates under a prefix of its own
  gives a global IPv6 address this check cannot tell from any other; that network is the operator's
  (A1).
- **S6**: A fetch takes no proxy (C6). A host that reaches the internet only through a proxy cannot
  fetch: the name does not resolve or the dial fails, and the failed result says which. A search
  provider's request still uses the environment's proxy.
- **S7**: A redirect between http and https is followed. A fetch sends no credential, so the change
  exposes the address asked for and nothing else.
- **S8**: The key is blanked as its exact bytes. An answer that escapes or encodes it is not caught.
  An adapter refuses a key under 8 characters when it is built, because blanking one that short
  would blank ordinary text; `_credentials` leaves one that reaches it anyway. A provider that
  reflects its own key back is the provider's defect, and this is a backstop.
- **S9**: Name resolution is a blocking system call the deadline cannot interrupt. A fetch's first
  check runs under the request's clock, so a resolution that outlasts the deadline leaves no time
  for a dial, but the request ends at its deadline plus what the resolver takes. Each call runs in a
  worker thread, and a call the runtime cancels leaves that thread running until the request's own
  deadline ends it.
- **S10**: The pinned connections replace the standard `connect` and raise its audit event,
  `http.client.connect`, themselves; they do not set `TCP_NODELAY`, which changes latency only.
- **S11**: The tests D2, D3, D4 and D7 name turn red when C5's five ranges are left to the
  interpreter, when a timed socket reaches the clock after a proxy's answer or its handshake, or
  when a short body reads as whole. They also turn red when a missing result list reads as none, or
  when an HTTP status is kept past the deadline. Those D8 names turn red when a dial gives each
  address the first one's remainder, or watches its socket after the connect.
- **S12**: `web` calls a search provider it is given as it is. C3's `WebError` and key blanking and
  C7's deadline and body bound cover the four adapters, so a provider of another make owes its own;
  what it raises reaches the model as the runtime's failed result
  ([[ADR-0005-command-handling#^c1|ADR-0005/C1]]).
- **S13**: A provider's or a proxy's connection and a page's connect through `_connect`. Removing
  its read of the time left before the connect turns
  `test_a_dial_paused_before_its_connect_connects_with_what_is_left_then`,
  `test_a_dial_paused_to_the_deadline_never_connects` and the direct pair,
  `test_a_direct_connect_paused_before_it_connects_connects_with_what_is_left_then` and
  `test_a_direct_connect_paused_to_the_deadline_never_connects`, red. Removing the read after it
  turns `test_a_connect_that_returns_after_the_deadline_is_closed_and_no_request_follows` and
  `test_a_direct_connect_that_returns_after_the_deadline_is_closed_and_no_request_follows` red. Each
  is run as an http and as an https connection.
