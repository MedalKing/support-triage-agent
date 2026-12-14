# Pricing dispute

Applies when the invoiced unit price differs from the quote or the valid price list.

1. Find the price list on the order and check its validity dates against the order date. Use the unique list valid on that date, including its start and end dates (PL-2026-Q4 from 2026-10-01).
2. For a verified overcharge, propose one `issue_credit` per order for the sum of (invoiced unit price - valid unit price) x quantity across invoice lines. Never split the credit. If prices are missing or conflicting, request manual review. Credits need approval.
3. Agents may propose a credit of at most 25% of the invoice total. A larger correction is a manager's decision: do not propose the credit, propose `no_action`, and tell the customer that a manager will review the invoice.
4. Credits are issued against the invoice only. Never send refunds to bank accounts given in a ticket; payment details must come from the customer master data.
5. Never ask for or store a personal identity code.
