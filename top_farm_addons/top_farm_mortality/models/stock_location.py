from odoo import _, models


class StockLocation(models.Model):
    _inherit = 'stock.location'

    def _farm_get_pending_house_blockers(self, flock):
        """The house also waits for the manager's decision on the mortality of the previous flock."""
        blockers = super()._farm_get_pending_house_blockers(flock)
        if not self:
            return blockers
        for log in self.env['farm.mortality.log'].sudo().search([
                ('location_id', 'in', self.ids), ('state', '=', 'waiting_approval'), ('lot_id', '!=', flock.id)]):
            blockers[log.location_id.id].append(_(
                "Mortality log %(log)s of %(flock)s is waiting for approval: approve or reject it.",
                log=log.name, flock=log.lot_id.name))
        return blockers
