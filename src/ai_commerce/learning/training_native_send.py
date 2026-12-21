"""Fixed typed Training transport, callable only inside protected custody."""
from ai_commerce.remote import cdp_doorbell


def _held():
    raise ValueError("TRAINING_NATIVE_CUSTODY_UNVERIFIED")


def send_first_reserved_training(*, ledger, request, offer, manifest, payload,
                                 dot, url, binding, account_id, inventory, guard,
                                 revalidate_grant, training_room_scope=None) -> None:
    """The one native attempt belonging to a *freshly* reserved original caller.

    Reconciliation never uses this method. Even in the presence of a second
    local caller the durable open fence permits only one native open. The
    owned tab stays open for the exact grade-only observer.
    """
    if request.round_id != offer.turn.round_id or ledger.native_manifest(request.round_id) != manifest:
        _held()
    capture = []
    current_tab = None
    click_invoked = False
    observations = []
    round_id = request.round_id
    adapter = cdp_doorbell.LocalChromeDoorbellAdapter(
        allow_submit=True, send_only=True, inventory=inventory,
    )

    def receive_tab(tab):
        nonlocal current_tab
        if type(tab) is not cdp_doorbell._FreshProjectTab:
            _held()
        if current_tab is None:
            if (tab.page, tab.document, tab.expected_url) != (None, None, None):
                _held()
        elif (tab.context_id, tab.target_id) != (current_tab.context_id, current_tab.target_id):
            _held()
        elif current_tab.page is None:
            if tab.page is None or tab.document is None or tab.expected_url != "about:blank":
                _held()
        elif (tab.page is not current_tab.page or tab.document is None
              or current_tab.expected_url != "about:blank" or tab.expected_url != url):
            _held()
        current_tab = tab

    def before_open():
        guard()
        revalidate_grant()
        if not ledger.fence_native_open(round_id=round_id, manifest_sha256=manifest):
            _held()

    def before_stage(refs):
        guard()
        revalidate_grant()
        if not ledger.fence_native_stage(round_id=round_id, manifest_sha256=manifest,
                                         document=current_tab.document, prior_refs=refs):
            _held()

    def before_send():
        guard()
        revalidate_grant()
        if not ledger.fence_native_click(round_id=round_id, manifest_sha256=manifest,
                                         document=current_tab.document):
            _held()

    def native_click_invoked(_deadline):
        nonlocal click_invoked
        # The already-fenced button is not authority. A grant can expire or
        # lose the pinned owner policy since the previous before_send check.
        guard()
        revalidate_grant()
        guard()
        if click_invoked or not ledger.native_click_still_allowed(
            round_id=round_id, manifest_sha256=manifest, document=current_tab.document,
        ):
            _held()
        click_invoked = True

    def record_user(ref):
        guard()
        if not click_invoked or not ledger.record_native_user(
            round_id=round_id, manifest_sha256=manifest, document=current_tab.document, user_ref=ref,
        ):
            _held()
        observations.append(ref)

    guard()
    with inventory._browser(binding.cdp_endpoint) as browser:
        common = dict(
            binding=binding, dot_url=url, message=offer.message, revalidate=guard,
            reserved_payload_sha256=payload, expected_dot_sha256=dot,
            training_send=offer.turn, account_id=account_id, _attached_browser=browser,
            **({"training_room_scope": training_room_scope} if training_room_scope is not None else {}),
        )
        opening = adapter.dot_decision_ui(**common, capture=capture.append,
                                          before_open=before_open, _fresh_tab=receive_tab)
        if (opening.code != "READY" or len(capture) != 1 or current_tab is None
                or current_tab.page is None or current_tab.expected_url != url
                or current_tab.document != capture[0].document
                or opening.document != current_tab.document or opening.dot_target_sha256 != dot):
            _held()
        reply = adapter.dot_decision_ui(
            **common, before_stage=before_stage, before_send=before_send,
            document=current_tab.document, prior_refs=capture[0].prior_refs,
            _owned_click=(current_tab, native_click_invoked), on_user_turn_witnessed=record_user,
        )
        if (reply.code != cdp_doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED
                or reply.document != current_tab.document or reply.dot_target_sha256 != dot
                or len(observations) != 1 or observations[0] != reply.turn_ref):
            _held()
