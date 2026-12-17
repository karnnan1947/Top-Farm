"""Transfer Price columns in the Top Farm reports.

The actual cost stays what the reports of top_farm_dashboard say it is. These extensions only add the internal margin
of the goods each flock consumed: cost at transfer price = actual cost + margin of the consumption move, as recorded
in the management cost ledger. Feed or medication that never came through a transfer has no margin: both costs agree.
"""
from odoo import fields, models, tools
from odoo.tools import SQL

from odoo.addons.top_farm_dashboard.models.report_sql import cost_ctes, flock_input_moves

# Internal margin released by each consumption move (feed logs, egg production), taken back by its returns
MOVE_UPLIFT = """
ic_move_uplift AS (
    SELECT stock_move_id, SUM(-margin_delta) AS uplift
      FROM ic_mgmt_cost_ledger
     WHERE held_in = 'stock' AND move_type IN ('consumption', 'mfg_out', 'customer_return')
       AND stock_move_id IS NOT NULL
     GROUP BY stock_move_id
)"""


def get_view_definition(report):
    """The SQL query that top_farm_dashboard just gave to the view of `report`, to build the extended view around it.

    It is read back from the database instead of being copied here, so a change made to the report in top_farm_dashboard
    is never overridden by an outdated copy. Inlined in the new view, it leaves one view under the report's name, which
    top_farm_dashboard drops and rebuilds when the analytic plans change."""
    report.env.cr.execute(SQL("SELECT pg_get_viewdef(%s::regclass)", report._table))
    return report.env.cr.fetchone()[0].rstrip().rstrip(';')


def replace_view(report, query):
    tools.drop_view_if_exists(report.env.cr, report._table)
    report.env.cr.execute(f"CREATE VIEW {report._table} AS ({query})")


def add_matched_margin(report, ctes, margins, key, columns):
    """Extend the view of a report whose rows do not show the stock move behind them.

    `margins` is a query giving the `margin` of the consumption moves with the `key` columns of the report row each one
    made; `columns` are computed from the report's columns and that margin. Rows alike in every key column cannot be
    told apart and share their margin equally. Both sets are stacked and read in one pass: joining them would be left
    to the estimates of the database, which are far off for such queries."""
    names = list(tools.sql.table_columns(report.env.cr, report._table))
    non_id = [name for name in names if name != 'id']
    select_cols = [
        f"row_number() OVER (ORDER BY {', '.join(non_id)}) AS id" if name == 'id' else name
        for name in names
    ]
    replace_view(report, f"""
        WITH {ctes}
        SELECT {', '.join(select_cols)}, {columns}
          FROM (
            SELECT x.*, COALESCE(SUM(x.move_margin) OVER w / NULLIF(COUNT(x.id) OVER w, 0), 0) AS margin
              FROM (
                SELECT {', '.join(names)}, NULL::numeric AS move_margin FROM ({get_view_definition(report)}) original
                UNION ALL
                SELECT {', '.join(name if name in key else 'NULL' for name in names)}, margin FROM ({margins}) moves
              ) x
            WINDOW w AS (PARTITION BY {', '.join(key)})
          ) y
         WHERE id IS NOT NULL""")


class FarmFeedReport(models.Model):
    _inherit = 'farm.feed.report'

    ic_transfer_margin = fields.Float(
        string='Transfer Margin', readonly=True, digits=(16, 2),
        help="Internal margin of the inter-company transfers included in what was consumed.")
    ic_transfer_cost = fields.Float(
        string='Transfer Price Cost', readonly=True, digits=(16, 2),
        help="Cost at the inter-company transfer price: actual cost plus transfer margin. Equal to the actual cost "
             "for goods that were not transferred.")
    ic_transfer_cost_per_unit = fields.Float(string='Transfer Cost / Unit', readonly=True, digits=(16, 4))

    def _read_group_select(self, table, aggregate_spec):
        # like cost_per_unit: the ratio of the group, never a sum of row prices
        if aggregate_spec == 'ic_transfer_cost_per_unit:sum':
            return SQL("CASE WHEN SUM(%(qty)s) = 0 THEN 0 ELSE SUM(%(cost)s)::float / SUM(%(qty)s) END",
                       cost=table['ic_transfer_cost'], qty=table['quantity'])
        return super()._read_group_select(table, aggregate_spec)

    def init(self):
        super().init()
        # a row of this report is a stock move and has its id
        replace_view(self, f"""
            WITH {MOVE_UPLIFT}
            SELECT original.*,
                   COALESCE(imu.uplift, 0) AS ic_transfer_margin,
                   original.cost + COALESCE(imu.uplift, 0) AS ic_transfer_cost,
                   CASE WHEN original.quantity > 0 THEN (original.cost + COALESCE(imu.uplift, 0)) / original.quantity
                        ELSE 0 END AS ic_transfer_cost_per_unit
              FROM ({get_view_definition(self)}) original
              LEFT JOIN ic_move_uplift imu ON imu.stock_move_id = original.id""")


class FarmProfitabilityReport(models.Model):
    _inherit = 'farm.profitability.report'

    ic_feed_cost = fields.Monetary(
        string='Feed Cost (Transfer Price)', currency_field='currency_id', readonly=True,
        help="Feed cost with the feed received from another company or business unit at its transfer price.")
    ic_medication_cost = fields.Monetary(
        string='Medication Cost (Transfer Price)', currency_field='currency_id', readonly=True)
    ic_transfer_margin = fields.Monetary(
        string='Transfer Margin', currency_field='currency_id', readonly=True,
        help="Internal margin of the inter-company transfers included in the feed and medication consumed.")
    ic_total_cost = fields.Monetary(
        string='Total Cost (Transfer Price)', currency_field='currency_id', readonly=True)
    ic_gross_profit = fields.Monetary(
        string='Management Gross Profit', currency_field='currency_id', readonly=True,
        help="Total revenue less the total cost at transfer price.")
    ic_operating_margin_pct = fields.Float(string='Management Margin (%)', readonly=True, digits=(16, 2))

    def _read_group_select(self, table, aggregate_spec):
        if aggregate_spec == 'ic_operating_margin_pct:sum':
            return SQL("CASE WHEN SUM(%(rev)s) = 0 THEN 0 ELSE SUM(%(profit)s) / SUM(%(rev)s) * 100 END",
                       rev=table['revenue'], profit=table['ic_gross_profit'])
        return super()._read_group_select(table, aggregate_spec)

    def init(self):
        super().init()
        # The margin follows the part of the move's cost that was charged to the flock: a cost split over several
        # accounts never counts it twice.
        add_matched_margin(
            self, f"{MOVE_UPLIFT}, {cost_ctes(self.env)}", """
                SELECT c.date, c.company_id, c.flock_lot_id, c.cage_location_id,
                       CASE WHEN c.cost_type = 'feed' THEN c.cost ELSE 0 END AS feed_cost,
                       CASE WHEN c.cost_type = 'medication' THEN c.cost ELSE 0 END AS medication_cost,
                       imu.uplift * c.cost / COALESCE(NULLIF(aml.balance, 0), NULLIF(-sm.value, 0)) AS margin
                  FROM costs c
                  JOIN ic_move_uplift imu ON imu.stock_move_id = c.stock_move_id
                  JOIN stock_move sm ON sm.id = c.stock_move_id
                  JOIN account_analytic_line aal ON aal.id = c.id
                  LEFT JOIN account_move_line aml ON aml.id = aal.move_line_id
                 WHERE c.cost_type IN ('feed', 'medication') AND c.cost <> 0""",
            ('date', 'company_id', 'flock_lot_id', 'cage_location_id', 'feed_cost', 'medication_cost'), """
                feed_cost + CASE WHEN feed_cost <> 0 THEN margin ELSE 0 END AS ic_feed_cost,
                medication_cost + CASE WHEN medication_cost <> 0 THEN margin ELSE 0 END AS ic_medication_cost,
                margin AS ic_transfer_margin,
                total_cost + margin AS ic_total_cost,
                gross_profit - margin AS ic_gross_profit,
                CASE WHEN revenue <> 0 THEN (gross_profit - margin) / revenue * 100 ELSE 0 END
                    AS ic_operating_margin_pct""")


class FarmFlockInvestmentReport(models.Model):
    _inherit = 'farm.flock.investment.report'

    ic_transfer_margin = fields.Monetary(
        string='Transfer Margin', currency_field='currency_id', readonly=True,
        help="Internal margin of the inter-company transfers included in the feed and medication consumed. Chicks "
             "and direct overheads carry none.")
    ic_transfer_cost = fields.Monetary(
        string='Expenditure (Transfer Price)', currency_field='currency_id', readonly=True,
        help="Expenditure with the feed and medication at their inter-company transfer price.")
    ic_cost_per_placed_bird = fields.Monetary(
        string='Transfer Cost / Placed Bird', currency_field='currency_id', readonly=True)
    ic_cost_per_bird = fields.Monetary(
        string='Transfer Cost / Live Bird', currency_field='currency_id', readonly=True)
    ic_cost_per_kg = fields.Monetary(
        string='Transfer Cost / kg Live Weight', currency_field='currency_id', readonly=True)

    def _read_group_select(self, table, aggregate_spec):
        # like cost_per_bird: a cost per bird only adds up within one flock
        if aggregate_spec in ('ic_cost_per_bird:sum', 'ic_cost_per_placed_bird:sum', 'ic_cost_per_kg:sum'):
            return SQL("CASE WHEN COUNT(DISTINCT %(flock)s) = 1 THEN SUM(%(value)s) END",
                       flock=table['flock_lot_id'], value=table[aggregate_spec.split(':')[0]])
        return super()._read_group_select(table, aggregate_spec)

    def init(self):
        super().init()
        add_matched_margin(
            self, f"{MOVE_UPLIFT}, {flock_input_moves(self.env)}", """
                SELECT fi.date, fi.company_id, fi.flock_lot_id, fi.input_type AS component, fi.product_id,
                       fi.sign * fi.qty AS quantity, fi.cost,
                       CASE WHEN fi.estimated THEN 'product_cost' ELSE 'stock' END AS cost_source,
                       imu.uplift AS margin
                  FROM flock_input fi
                  JOIN ic_move_uplift imu ON imu.stock_move_id = fi.move_id
                 WHERE NOT fi.laying_phase""",
            ('date', 'company_id', 'flock_lot_id', 'component', 'product_id', 'quantity', 'cost', 'cost_source'), """
                margin AS ic_transfer_margin,
                cost + margin AS ic_transfer_cost,
                CASE WHEN placed_bird_count > 0 THEN (cost + margin) / placed_bird_count ELSE 0 END
                    AS ic_cost_per_placed_bird,
                CASE WHEN bird_count > 0 THEN (cost + margin) / bird_count ELSE 0 END AS ic_cost_per_bird,
                CASE WHEN kg_produced > 0 THEN (cost + margin) / kg_produced ELSE 0 END AS ic_cost_per_kg""")
