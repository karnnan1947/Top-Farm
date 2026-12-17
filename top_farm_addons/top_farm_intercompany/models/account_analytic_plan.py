from odoo import fields, models


class AccountAnalyticPlan(models.Model):
    _inherit = 'account.analytic.plan'

    ic_is_business_unit = fields.Boolean(
        string='Business Units',
        help="The accounts of this plan are the business units (profit centres) of the management reports.")

    def _farm_drop_views(self):
        """While a plan is deleted, Odoo recreates the views it finds missing at a point where the column of the plan is
        gone but the plan is not: the farm reports then read a missing column and the deletion fails. An empty
        stand-in prevents it, and top_farm_dashboard rebuilds the reports once the plan is deleted."""
        super()._farm_drop_views()
        for name in self._FARM_VIEWS:
            self.env.cr.execute(f"CREATE VIEW {self.env[name]._table} AS (SELECT 1 AS id WHERE FALSE)")
