"""One read-only active-account roster, also consumed by the host patrol."""

ACCOUNTS = """
 SELECT a.account_id, a.upstream_email, a.tier, a.slot_id,
        a.egress_id, a.binding_revision, a.updated_at,
        coalesce(s.name, '') AS slot_name,
        coalesce(e.label, '') AS egress_name
 FROM accounts a
 LEFT JOIN public_slots s ON s.slot_id=a.slot_id AND s.state<>'deleted'
 LEFT JOIN egress e ON e.egress_id=a.egress_id
 WHERE a.status='active' AND a.purpose<>'off'
 AND NOT EXISTS (SELECT 1 FROM pool_archive p
                 WHERE p.resource='accounts' AND p.target=a.account_id)
"""

FIELDS = ('account_id,upstream_email,tier,slot_id,egress_id,binding_revision,'
          'updated_at,slot_name,egress_name')
