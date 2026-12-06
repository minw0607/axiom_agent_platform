"""Webhooks: a signed notification when a job reaches a status a client cares about
(ADR 0002, ADR 0020, threat model T-15).

A notification carries no job content, only which job changed and to what status; the
client fetches the job with its own key, so a webhook never widens what anyone can read.

    destination.py  URL rules and the SSRF checks, before registration and before each send
    signing.py      per-webhook secrets derived from a server key, and the signature header
    delivery.py     the worker's loop that sends due deliveries with retries and backoff
"""
