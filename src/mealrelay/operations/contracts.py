"""Operational confirmations that survive catalogue rollback.

The versioned catalogue (``editions``/``attributes``) is an immutable
snapshot chain: a rollback restores an old generation verbatim.  Confirmed
stop-sale and resume-supply verdicts are operational facts owned by the
street desk, so they live in a separate append-only ledger and are projected
onto the restored view at read time.

A resume confirmation is only authoritative for the dish content it was
verified against.  Matching a confirmation by stall id alone and applying it
to the rolled-back (older, unverified) card is the failure mode this module
prevents: the content binding must match, or the confirmed card itself is
carried as the verified overlay.
"""

from dataclasses import dataclass
import re

from ..domain import (
    CounterListing,
    InputError,
    canonical,
    fingerprint,
    integer,
    object_value,
    wording,
)

STOP_SALE = 'stop-sale'
RESUME_SUPPLY = 'resume-supply'

# Machine reason codes shared with the gate / receipt attribution.
REASON_STOP = 'confirmed-stop-sale'
REASON_RESUME_MATCHED = 'resume-confirmation-matched'
REASON_RESUME_MENU = 'resume-confirmed-verified-menu'
REASON_MISMATCH = 'resume-confirmation-content-mismatch'
REASON_NO_BINDING = 'resume-confirmation-binding-missing'

# Verdict decisions returned to operators and stored with rollback receipts.
DECISION_STOP_HONOURED = 'stop-sale-honoured'
DECISION_RESUME_MATCHED = 'resume-menu-matched'
DECISION_RESUME_RETAINED = 'resume-verified-menu-retained'
DECISION_RESUME_UNBOUND = 'resume-accepted-on-restored-catalogue'
DECISION_MISMATCH_DENIED = 'resume-menu-mismatch-denied'
DECISION_BINDING_DENIED = 'resume-binding-missing-denied'

CONFIRMATION_CODES = (
    REASON_STOP,
    REASON_RESUME_MATCHED,
    REASON_RESUME_MENU,
    REASON_MISMATCH,
    REASON_NO_BINDING,
)

_KIND_ALIASES = {
    'stop-sale': STOP_SALE,
    'stop_sale': STOP_SALE,
    'stop selling': STOP_SALE,
    'stop-selling': STOP_SALE,
    'stop': STOP_SALE,
    'stopped': STOP_SALE,
    'sold-out': STOP_SALE,
    'soldout': STOP_SALE,
    'withdraw': STOP_SALE,
    'withdrawn': STOP_SALE,
    'confirmed-stop': STOP_SALE,
    'confirm-stop': STOP_SALE,
    'stop-confirmation': STOP_SALE,
    '停售': STOP_SALE,
    '确认停售': STOP_SALE,
    '停止售餐': STOP_SALE,
    '停止供餐': STOP_SALE,
    '停供': STOP_SALE,
    'resume-supply': RESUME_SUPPLY,
    'resume_supply': RESUME_SUPPLY,
    'resume supplying': RESUME_SUPPLY,
    'resume-supplying': RESUME_SUPPLY,
    'resume': RESUME_SUPPLY,
    'resumed': RESUME_SUPPLY,
    'resupply': RESUME_SUPPLY,
    're-supply': RESUME_SUPPLY,
    'confirmed-resume': RESUME_SUPPLY,
    'confirm-resume': RESUME_SUPPLY,
    'resume-confirmation': RESUME_SUPPLY,
    '复供': RESUME_SUPPLY,
    '确认复供': RESUME_SUPPLY,
    '恢复供餐': RESUME_SUPPLY,
    '恢复供应': RESUME_SUPPLY,
    '复工': RESUME_SUPPLY,
}


def normalize_kind(value):
    if value is None:
        return ''
    key = re.sub(r'[\s_]+', '-', str(value).strip().casefold())
    return _KIND_ALIASES.get(key, _KIND_ALIASES.get(str(value).strip(), ''))


def menu_identity(record):
    """Stable content identity of the dishes a confirmation was checked on.

    The identity follows the business content of the card (label, body, tags,
    grouping, effective interval and serving metadata) but not transport
    quirks such as key ordering or int-vs-float numeric coercion performed by
    the publication metadata validator.  Two cards with the same dishes and
    serving contract compare equal even if they were written by different
    releases.
    """
    if isinstance(record, CounterListing):
        card = record
        raw_meta = dict(card.stall_details)
    else:
        parsed_raw = object_value(record, 'confirmed record')
        card = CounterListing.parse(parsed_raw)
        raw_meta = dict(card.stall_details)
    # Apply the same metadata normalisation the publication path persists so a
    # digest computed from a source card equals the digest of its stored edition.
    from ..counter_feed.contracts import catalogue_metadata
    try:
        meta = catalogue_metadata(raw_meta)
    except InputError:
        meta = raw_meta
    return {
        'id': card.key,
        'label': card.label,
        'group': card.group,
        'text': card.text,
        'tags': list(card.tags),
        'roles': sorted(card.roles),
        'begin': card.begin,
        'until': card.until,
        'updated': card.updated,
        'meta': meta,
    }


def menu_digest(record):
    return fingerprint(canonical(menu_identity(record)))


def dishes_digest(dishes):
    items = list(dishes)
    if not items or not all(isinstance(item, str) and item.strip() for item in items):
        raise InputError('confirmation dishes must be non-empty strings')
    return fingerprint(canonical({'dishes': sorted(wording(item, 'dish', 120) for item in items)}))


@dataclass(frozen=True)
class Confirmation:
    """One durable operational verdict about a stall."""

    id: str
    kind: str
    stall: str
    at: int
    reason: str
    record: dict | None
    binding: str | None
    source: str

    def to_dict(self):
        return {
            'id': self.id,
            'kind': self.kind,
            'stall': self.stall,
            'at': self.at,
            'reason': self.reason,
            'record': self.record,
            'menu_digest': self.binding,
            'source': self.source,
        }

    @classmethod
    def decode(cls, raw):
        if isinstance(raw, Confirmation):
            return raw
        data = object_value(raw, 'confirmation')

        kind_source = (data.get('kind') or data.get('type') or data.get('action')
                       or data.get('status') or data.get('state') or data.get('verdict')
                       or data.get('decision'))
        kind = normalize_kind(kind_source)
        if kind not in (STOP_SALE, RESUME_SUPPLY):
            # Some operational feeds encode the verdict as a boolean-ish flag.
            if data.get('stop_sale') is True or data.get('stopped') is True \
                    or data.get('sold_out') is True:
                kind = STOP_SALE
            elif data.get('resumed') is True or data.get('resume_supply') is True \
                    or data.get('resupplied') is True:
                kind = RESUME_SUPPLY
        if kind not in (STOP_SALE, RESUME_SUPPLY):
            raise InputError('confirmation kind must be stop-sale or resume-supply')

        # A dedicated confirmation carries its own id; in change-envelope shape
        # the bare ``id`` is the stall reference (see Mutation.decode).
        raw_reference = data.get('id', '')
        raw_reference = raw_reference if isinstance(raw_reference, str) else ''
        dedicated_id = data.get('confirmation_id') or data.get('event_id') or data.get('key')
        if dedicated_id:
            event_id = wording(dedicated_id, 'confirmation id', 80)
        elif raw_reference and (data.get('stall') or data.get('stall_id') or data.get('record_id')
                                or data.get('target') or data.get('kind') or data.get('type')):
            event_id = wording(raw_reference, 'confirmation id', 80)
        else:
            event_id = ''
        embedded_record = data.get('record') if isinstance(data.get('record'), dict) else None
        stall = wording(
            data.get('stall') or data.get('stall_id') or data.get('record_id')
            or data.get('target') or data.get('counter_id') or data.get('counter')
            or (embedded_record or {}).get('id') or raw_reference or '',
            'confirmation stall', 80,
        )
        if not stall:
            raise InputError('confirmation target stall is required')

        at = integer(data.get('at', data.get('effective', data.get('confirmed_at', data.get('updated', 0)))),
                     'confirmation time')
        reason = wording(data.get('reason') or data.get('note') or data.get('message') or '',
                         'confirmation reason', 200)
        source = wording(data.get('source') or data.get('actor') or data.get('operator') or 'desk',
                         'confirmation source', 80)

        record = None
        binding = None
        if embedded_record is not None:
            # Normalise through the same card validator used by publications so
            # the overlay card carries checked metadata.  The verified card is
            # bound to the confirmation's target stall.
            from ..counter_feed.contracts import validated_record
            record = dict(validated_record(embedded_record), id=stall)
            binding = menu_digest(record)

        explicit = data.get('menu_digest') or data.get('content_digest') or data.get('record_digest') \
            or data.get('binding') or data.get('menu_fingerprint')
        if explicit is not None and str(explicit).strip():
            explicit = wording(explicit, 'menu binding', 128)
            if binding is not None and explicit != binding:
                raise InputError('confirmation menu binding conflicts with the carried record')
            binding = explicit

        dishes = data.get('dishes') or data.get('menu')
        if dishes is not None:
            if not isinstance(dishes, list):
                raise InputError('confirmation dishes must be a list')
            dish_binding = dishes_digest(dishes)
            if binding is not None and binding != dish_binding:
                raise InputError('confirmation menu binding conflicts with the dishes list')
            binding = dish_binding

        if not event_id:
            event_id = 'conf-' + fingerprint(canonical(data))[:16]

        return cls(event_id, kind, stall, at, reason, record, binding, source)


def decode_many(values, label='confirmations'):
    if values is None:
        return []
    if isinstance(values, Confirmation):
        return [values]
    if isinstance(values, dict):
        # A single confirmation object, or an envelope wrapping a list.
        for key in ('confirmations', 'confirmation', 'operations', 'operational_events',
                    'operational_confirmations', 'verdicts', 'decisions', 'events',
                    'ops', 'confirm', 'confirms', 'items'):
            if isinstance(values.get(key), list):
                values = values[key]
                break
        else:
            return [Confirmation.decode(values)]
    if not isinstance(values, list):
        raise InputError(f'{label}: expected a list of confirmations')
    return [Confirmation.decode(item) for item in values]
