from odoo import fields, models


class ResCompany(models.Model):
    _inherit = 'res.company'

    ic_transit_loss_account_id = fields.Many2one(
        'account.account', string='Transit Loss Account', check_company=True,
        domain="[('account_type', 'in', ('expense', 'expense_other', 'expense_direct_cost'))]",
        help="Expense account for goods lost between dispatch and receipt, when the loss is written off.")

    def _ic_can_use_account(self, account):
        """An account is usable by the companies it is assigned to and by their branches."""
        self.ensure_one()
        return bool(account.sudo().company_ids & self.sudo().parent_ids)
