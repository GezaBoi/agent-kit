"""Shared argparse diagnostics for agent-kit commands."""
import argparse
from difflib import get_close_matches


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, example=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.example = example

    def _check_value(self, action, value):
        # Only subparser choices are commands. Leave enum and positional
        # argument validation to argparse.
        if isinstance(action, argparse._SubParsersAction) and value not in action.choices:
            message = f'unknown command {value!r}'
            matches = get_close_matches(value, action.choices, n=1)
            if matches:
                message += f'. Did you mean {matches[0]!r}?'
            else:
                message += f'. Run {self.prog} --help for commands.'
            raise argparse.ArgumentError(action, message)
        super()._check_value(action, value)

    def error(self, message):
        if self.example:
            message += '\nExample: ' + self.example
        super().error(message)
