"""Works app: all domain models and the demo seed command.

Per MINI_CONTRACT all domain models live in ``works.models`` (Work, Source,
SourceVersion, Fragment, Shingle, Check, Match, Decision, Delivery) so there
is a single migration graph. Other apps import/re-export from here.
"""
