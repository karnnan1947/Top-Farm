from datetime import timedelta

from odoo import models


class ProductProduct(models.Model):
    _inherit = 'product.product'

    def _correct_inventory_valuation(self, from_date):
        res = super()._correct_inventory_valuation(from_date)
        self._ic_refresh_cost_corrections(from_date)
        return res

    def _ic_refresh_cost_corrections(self, from_date):
        """Returns leave the difference between the average and their original cost in the remaining stock (see
        stock.move._ic_keep_original_cost). When the past is revalued from `from_date`, that average was another one."""
        company = self.env.company
        corrections = self.env['stock.move'].sudo().search([
            ('ic_role', '=', 'cost_correction'), ('product_id', 'in', self.ids), ('company_id', '=', company.id),
            ('date', '>=', from_date)], order='date, id')
        changed = self.browse()
        for correction in corrections:
            dispatch = correction.ic_dispatch_move_id
            product = dispatch.product_id.with_env(self.env).with_context(allowed_company_ids=company.ids)
            average = product._run_avco(at_date=dispatch.date - timedelta(seconds=1))[0][product.id]
            value = company.currency_id.round(average * dispatch.quantity_product_uom) - dispatch.ic_posted_value
            if company.currency_id.compare_amounts(value, correction.value):
                correction.value = value
                changed |= product
        if changed:
            changed.with_context(allowed_company_ids=company.ids)._update_standard_price()
