"""Typed, opt-in merge train configuration from the default branch overlay."""
from dataclasses import dataclass, field, fields
import re

from .merge_train_approval import LOGIN


IMAGE = re.compile(r'[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}')
WORKFLOW = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\.ya?ml')


@dataclass(frozen=True)
class RequiredCheck:
    app_id: int
    workflow: str | None = None


@dataclass(frozen=True)
class MergeTrainConfig:
    enabled: bool = False
    branch_prefixes: tuple[str, ...] = ()
    authors: tuple[str, ...] = ()
    approvers: tuple[str, ...] = ()
    required_checks: dict[str, RequiredCheck] = field(default_factory=dict)
    min_batch: int = 6
    max_wait_hours: int = 24
    batch_cap: int = 16
    bisect_runs: int = 4
    single_lane_paths: tuple[str, ...] = ()
    urgent_label: str | None = None
    single_lane_label: str | None = None
    approval_hook: tuple[str, ...] = ()
    pre_merge_hook: tuple[str, ...] = ()
    test_command: tuple[str, ...] = ()
    test_image: str | None = None


def _text(value, limit=256):
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value and all(
        ord(char) >= 32 and ord(char) != 127 for char in value
    )


def _invalid(key):
    raise ValueError(f'invalid merge_train.{key}')


def _checks(value):
    if not isinstance(value, dict):
        _invalid('required_checks')
    result = {}
    for name, check in value.items():
        if isinstance(check, dict) and set(check) == {'app_id', 'workflow'}:
            app_id, workflow = check['app_id'], check['workflow']
            if not isinstance(workflow, str) or not WORKFLOW.fullmatch(workflow):
                _invalid('required_checks')
        else:
            app_id, workflow = check, None
        if not _text(name) or type(app_id) is not int or not 1 <= app_id <= 2**53 - 1:
            _invalid('required_checks')
        result[name] = RequiredCheck(app_id, workflow)
    return result


def validate_merge_train(data):
    """Validate a parsed [merge_train] table, including dormant settings."""
    if not isinstance(data, dict) or set(data) - {item.name for item in fields(MergeTrainConfig)}:
        _invalid('configuration')
    options = dict(data)
    for key in ('branch_prefixes', 'authors', 'approvers', 'single_lane_paths',
                'approval_hook', 'pre_merge_hook', 'test_command'):
        if key not in options:
            continue
        value = options[key]
        if not isinstance(value, list) or not all(_text(item, 4096) for item in value):
            _invalid(key)
        if key in ('authors', 'approvers'):
            if not all(LOGIN.fullmatch(item.removesuffix('[bot]') if key == 'authors' else item)
                       for item in value):
                _invalid(key)
            value = [item.lower() for item in value]
        if key in ('approval_hook', 'pre_merge_hook', 'test_command') and value and value[0].startswith('-'):
            _invalid(key)
        options[key] = tuple(value)
    for key in ('urgent_label', 'single_lane_label'):
        if key in options and not _text(options[key], 50):
            _invalid(key)
    if 'required_checks' in options:
        options['required_checks'] = _checks(options['required_checks'])
    config = MergeTrainConfig(**options)
    if type(config.enabled) is not bool:
        _invalid('enabled')
    for key, low, high in (('min_batch', 1, 16), ('max_wait_hours', 0, 8760),
                           ('batch_cap', 1, 16), ('bisect_runs', 0, 4)):
        value = getattr(config, key)
        if type(value) is not int or not low <= value <= high:
            _invalid(key)
    if config.min_batch > config.batch_cap:
        _invalid('min_batch')
    if 'test_image' in options and (not isinstance(config.test_image, str)
                                    or not IMAGE.fullmatch(config.test_image)):
        _invalid('test_image')
    if config.enabled:
        if not (config.branch_prefixes or config.authors):
            _invalid('branch_prefixes or authors')
        for key in ('approvers', 'test_command', 'test_image'):
            if not getattr(config, key):
                _invalid(key)
        if 'required_checks' not in options:
            _invalid('required_checks')
    return config
