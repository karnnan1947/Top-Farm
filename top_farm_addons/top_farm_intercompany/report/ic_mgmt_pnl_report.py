from odoo import fields, models, tools


class IcMgmtPnlReport(models.Model):
    """Divisional management P&L.

    Three sources, every amount signed as its effect on profit:
    - posted income and expense entries, split by the business unit of their analytic distribution;
    - internal sales, internal cost of sales and realized margin of the management cost ledger;
    - the elimination of the margin that moved into or out of stock.

    The grand total is the statutory profit: that is the elimination bridge.
    """
    _name = 'ic.mgmt.pnl.report'
    _description = 'Divisional Management P&L'
    _auto = False
    _order = 'date desc, id'

    date = fields.Date(readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    currency_id = fields.Many2one('res.currency', readonly=True)
    segment = fields.Selection([
        ('1_unit', 'Business Units'),
        ('2_unassigned', 'Without Business Unit'),
        ('3_elimination', 'Elimination of Unrealized Margin'),
    ], readonly=True)
    unit_id = fields.Many2one('account.analytic.account', string='Business Unit', readonly=True)
    line_type = fields.Selection([
        ('01_revenue', 'External Revenue'),
        ('02_internal_revenue', 'Internal Revenue'),
        ('03_cost_of_sales', 'Cost of Sales (Actual)'),
        ('04_internal_cost', 'Internal Cost of Sales'),
        ('05_margin_realized', 'Internal Margin in Goods Used'),
        ('06_other_income', 'Other Income'),
        ('07_expense', 'Expenses'),
        ('08_depreciation', 'Depreciation'),
        ('09_elimination', 'Unrealized Margin in Stock'),
    ], string='Line', readonly=True)
    nature = fields.Selection([
        ('1_controllable', 'Controllable'),
        ('2_allocated', 'Allocated Overheads'),
        ('3_other', 'Not Assigned'),
    ], string='Controllable / Allocated', readonly=True,
        help="An expense shared between several business units by its analytic distribution is an allocated overhead.")
    account_id = fields.Many2one('account.account', readonly=True)
    product_id = fields.Many2one('product.product', readonly=True)
    move_id = fields.Many2one('account.move', string='Journal Entry', readonly=True)
    transfer_id = fields.Many2one('ic.stock.transfer', string='Transfer', readonly=True)
    amount = fields.Monetary(string='Profit', readonly=True, help="Income is positive, costs are negative.")

    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        self.env.cr.execute(f"""
            CREATE OR REPLACE VIEW {self._table} AS (
            WITH unit AS (
                SELECT account.id
                  FROM account_analytic_account account
                  JOIN account_analytic_plan plan ON plan.id = account.root_plan_id
                 WHERE plan.ic_is_business_unit
            ),
            entry AS (
                SELECT aml.id, aml.date, aml.company_id, aml.account_id, aml.product_id, aml.move_id,
                       -aml.balance AS amount, aml.analytic_distribution,
                       CASE account.account_type
                            WHEN 'income' THEN '01_revenue'
                            WHEN 'income_other' THEN '06_other_income'
                            WHEN 'expense_direct_cost' THEN '03_cost_of_sales'
                            WHEN 'expense_depreciation' THEN '08_depreciation'
                            ELSE '07_expense' END AS line_type
                  FROM account_move_line aml
                  JOIN account_account account ON account.id = aml.account_id
                 WHERE aml.parent_state = 'posted'
                   AND (account.account_type LIKE 'income%' OR account.account_type LIKE 'expense%')
            ),
            -- A distribution key may combine accounts of several plans ("flock,unit")
            tagged AS (
                SELECT entry.id AS entry_id, unit.id AS unit_id, SUM(dist.percentage::numeric) / 100 AS share
                  FROM entry
                 CROSS JOIN LATERAL jsonb_each_text(entry.analytic_distribution) AS dist(accounts, percentage)
                 CROSS JOIN LATERAL regexp_split_to_table(dist.accounts, ',') AS part(account_id)
                  JOIN unit ON unit.id::text = part.account_id
                 WHERE jsonb_typeof(entry.analytic_distribution) = 'object'
                 GROUP BY entry.id, unit.id
            ),
            tagged_total AS (
                SELECT entry_id, SUM(share) AS share, COUNT(*) AS units FROM tagged GROUP BY entry_id
            ),
            -- Stock entries without a unit take the one of the stock they come from
            stock_unit AS (
                SELECT DISTINCT ON (entry.id) entry.id AS entry_id,
                       COALESCE(source.ic_effective_unit_id, dest.ic_effective_unit_id) AS unit_id
                  FROM entry
                  JOIN stock_move sm ON sm.account_move_id = entry.move_id AND sm.product_id = entry.product_id
                  JOIN stock_location source ON source.id = sm.location_id
                  JOIN stock_location dest ON dest.id = sm.location_dest_id
                 WHERE NOT EXISTS (SELECT 1 FROM tagged_total WHERE tagged_total.entry_id = entry.id)
                 ORDER BY entry.id, sm.id
            ),
            line AS (
                SELECT 1 AS source, entry.id AS source_id, entry.date, entry.company_id, tagged.unit_id,
                       entry.line_type, entry.account_id, entry.product_id, entry.move_id, NULL::integer AS transfer_id,
                       CASE WHEN total.units > 1 THEN '2_allocated' ELSE '1_controllable' END AS nature,
                       entry.amount * tagged.share AS amount
                  FROM entry
                  JOIN tagged ON tagged.entry_id = entry.id
                  JOIN tagged_total total ON total.entry_id = entry.id
                UNION ALL
                SELECT 2, entry.id, entry.date, entry.company_id, stock_unit.unit_id,
                       entry.line_type, entry.account_id, entry.product_id, entry.move_id, NULL,
                       CASE WHEN stock_unit.unit_id IS NULL THEN '3_other' ELSE '1_controllable' END,
                       entry.amount * (1 - COALESCE(total.share, 0))
                  FROM entry
                  LEFT JOIN tagged_total total ON total.entry_id = entry.id
                  LEFT JOIN stock_unit ON stock_unit.entry_id = entry.id
                 WHERE ABS(1 - COALESCE(total.share, 0)) > 0.000001
                UNION ALL
                SELECT 3, ledger.id, ledger.date, ledger.company_id, ledger.unit_id,
                       '02_internal_revenue', NULL, ledger.product_id, NULL, ledger.transfer_id,
                       '1_controllable', ledger.internal_revenue
                  FROM ic_mgmt_cost_ledger ledger WHERE ledger.internal_revenue != 0
                UNION ALL
                SELECT 4, ledger.id, ledger.date, ledger.company_id, ledger.unit_id,
                       '04_internal_cost', NULL, ledger.product_id, NULL, ledger.transfer_id,
                       '1_controllable', -ledger.internal_cost
                  FROM ic_mgmt_cost_ledger ledger WHERE ledger.internal_cost != 0
                UNION ALL
                SELECT 5, ledger.id, ledger.date, ledger.company_id, ledger.unit_id,
                       '05_margin_realized', NULL, ledger.product_id, NULL, ledger.transfer_id,
                       '1_controllable', -ledger.cost_uplift
                  FROM ic_mgmt_cost_ledger ledger WHERE ledger.cost_uplift != 0
                UNION ALL
                SELECT 6, ledger.id, ledger.date, ledger.company_id, NULL,
                       '09_elimination', NULL, ledger.product_id, NULL, ledger.transfer_id,
                       '3_other', -ledger.margin_delta
                  FROM ic_mgmt_cost_ledger ledger WHERE ledger.margin_delta != 0
            )
            SELECT ROW_NUMBER() OVER (ORDER BY line.source, line.source_id, line.unit_id) AS id,
                   line.date, line.company_id, company.currency_id, line.unit_id, line.line_type, line.nature,
                   CASE WHEN line.source = 6 THEN '3_elimination'
                        WHEN line.unit_id IS NULL THEN '2_unassigned'
                        ELSE '1_unit' END AS segment,
                   line.account_id, line.product_id, line.move_id, line.transfer_id, line.amount
              FROM line
              JOIN res_company company ON company.id = line.company_id
            )""")
