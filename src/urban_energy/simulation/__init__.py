"""Simulation / coordination layer.

M0 provides mock_loop.py only — a deterministic plumbing smoke that exercises
the contract types and run-directory machinery end to end. The real causal
coordinator and ActionResolver are owned by M5; the real physics backend by M2.
"""
