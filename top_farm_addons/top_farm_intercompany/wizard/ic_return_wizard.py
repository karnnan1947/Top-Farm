from odoo import Command, api, fields, models, _
from odoo.exceptions import AccessError, UserError

from ..models.ic_stock_transfer import GROUP_APPROVER


class IcReturnWizard(models.TransientModel):
    _name = 'ic.return.wizard'
    _description = 'Return or Write Off Transferred Goods'

    transfer_id = fields.Many2one('ic.stock.transfer', required=True, readonly=True, ondelete='cascade')
    mode = fields.Selection([
        ('received', 'Return received goods'),
        ('transit', 'Return unreceived goods to the source'),
        ('write_off', 'Write off goods lost in transit'),
    ], required=True, readonly=True)
    reason = fields.Char()
    source_company_id = fields.Many2one(related='transfer_id.source_company_id')
    dest_company_id = fields.Many2one(related='transfer_id.dest_company_id')
    loss_side = fields.Selection(
        [('source', 'Sending company'), ('dest', 'Receiving company')], string='Loss Borne By', default='source',
        help="The company whose profit and loss takes the actual cost of the lost goods.")
    line_ids = fields.One2many(
        'ic.return.wizard.line', 'wizard_id', compute='_compute_line_ids', store=True, readonly=False)

    @api.depends('transfer_id', 'mode')
    def _compute_line_ids(self):
        for wizard in self:
            lines = []
            for line in wizard.transfer_id.sudo().line_ids:
                available = line.qty_returnable if wizard.mode == 'received' \
                    else sum(qty for _move, qty in wizard._get_open_receipts(line))
                if line.uom_id.compare(available, 0) > 0:
                    # Losing goods is the exception: never propose to write everything off
                    proposed = 0 if wizard.mode == 'write_off' else available
                    lines.append(Command.create({'transfer_line_id': line.id, 'quantity': proposed}))
            wizard.line_ids = [Command.clear(), *lines]

    @api.model
    def _get_open_receipts(self, line):
        """[(receipt move, its open quantity in the unit of the line)]"""
        receipts = line.sudo().move_ids.filtered(
            lambda m: m.ic_role == 'receipt' and m.state not in ('done', 'cancel')).sorted('id')
        return [(move, move.uom_id._compute_quantity(move.product_uom_qty, line.uom_id)) for move in receipts]

    def action_confirm(self):
        self.ensure_one()
        self.transfer_id.check_access('read')
        if not (self.reason or '').strip():
            raise UserError(_("Give a reason: it is kept on the transfer for the audit trail."))
        lines = self.line_ids.filtered(lambda line: line.uom_id.compare(line.quantity, 0) > 0)
        if not lines:
            raise UserError(_("Enter at least one quantity."))
        for line in lines:
            if line.uom_id.compare(line.quantity, line.qty_available) > 0:
                raise UserError(_("%(product)s: at most %(qty)s %(uom)s.", product=line.product_id.display_name,
                                  qty=line.qty_available, uom=line.uom_id.name))
        if self.mode == 'received':
            return self._return_received(lines)
        if self.mode == 'transit':
            self._return_from_transit(lines)
        else:
            self._write_off(lines)
        return {'type': 'ir.actions.act_window_close'}

    def _log(self, title, lines):
        self.transfer_id.sudo().message_post(body=_(
            "%(title)s by %(user)s: %(lines)s. Reason: %(reason)s", title=title, user=self.env.user.name,
            lines=", ".join(f"{line.quantity:g} {line.uom_id.name} {line.product_id.display_name}" for line in lines),
            reason=self.reason))

    def _return_received(self, lines):
        """A transfer the other way round, at the original cost and the original transfer price."""
        origin = self.transfer_id.sudo()
        transfer = self.env['ic.stock.transfer'].sudo().create({
            'route_id': origin.route_id.id,
            'is_return': True,
            'origin_transfer_id': origin.id,
            'return_reason': self.reason,
            'source_location_id': origin.dest_location_id.id,
            'dest_location_id': origin.source_location_id.id,
            'state': 'to_approve',
            'requested_by_id': self.env.user.id,
            'line_ids': [Command.create({
                'product_id': line.product_id.id,
                'uom_id': line.uom_id.id,
                'qty_requested': line.quantity,
                'origin_line_id': line.transfer_line_id.id,
            }) for line in lines],
        })
        transfer._check_ready()
        self._log(_("Return %s requested", transfer.name), lines)
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'ic.stock.transfer',
            'res_id': transfer.id,
            'view_mode': 'form',
        }

    def _release_receipts(self, line):
        """Take the wizard quantity off the open receipts. Returns [(dispatch move, quantity in product unit)]."""
        transfer_line = line.transfer_line_id.sudo()
        remaining, released = line.quantity, []
        for receipt, open_qty in self._get_open_receipts(transfer_line):
            if transfer_line.uom_id.compare(remaining, 0) <= 0:
                break
            taken = min(remaining, open_qty)
            remaining -= taken
            receipt = receipt.with_company(receipt.company_id)
            receipt._do_unreserve()
            if transfer_line.uom_id.compare(taken, open_qty) == 0:
                receipt.with_context(ic_allow_cancel=True)._action_cancel()
            else:
                receipt.product_uom_qty -= transfer_line.uom_id._compute_quantity(taken, receipt.uom_id)
                receipt._action_assign()
            released.append((receipt.ic_dispatch_move_id, transfer_line.uom_id._compute_quantity(
                taken, receipt.product_id.uom_id)))
        return released

    def _return_from_transit(self, lines):
        transfer = self.transfer_id.sudo()
        released = [item for line in lines for item in self._release_receipts(line)]
        picking = transfer._create_picking(
            role='transit_return',
            company=transfer.source_company_id,
            picking_type=transfer.source_warehouse_id.in_type_id,
            location=transfer._get_transit_location(),
            location_dest=transfer.source_location_id,
            move_vals_list=[dispatch._ic_prepare_from_transit(qty, dispatch.product_id.uom_id)
                            for dispatch, qty in released])
        picking.action_assign()
        self._log(_("Return to source %s created", picking.name), lines)

    def _write_off(self, lines):
        if not self.env.user.has_group(GROUP_APPROVER):
            raise AccessError(_("Only a Transfer Approver can write off goods."))
        transfer = self.transfer_id.sudo()
        company = transfer.source_company_id if self.loss_side == 'source' else transfer.dest_company_id
        if company not in self.env.user.company_ids:
            raise AccessError(_("You cannot post a loss in %s.", company.name))
        if not company.ic_transit_loss_account_id:
            raise UserError(_("Set the Transit Loss account of %s in the settings.", company.name))
        if not company.scrap_location_id:
            raise UserError(_("%s has no inventory loss location.", company.name))
        released = [item for line in lines for item in self._release_receipts(line)]
        moves = self.env['stock.move'].sudo().with_company(company).create([{
            **dispatch._ic_prepare_from_transit(qty, dispatch.product_id.uom_id),
            'company_id': company.id,
            'location_id': transfer._get_transit_location().id,
            'location_dest_id': company.scrap_location_id.id,
            'ic_role': 'write_off',
            'origin': transfer.name,
            'reference': transfer.name,
        } for dispatch, qty in released])
        moves._action_confirm(merge=False)
        moves._action_assign()
        moves.picked = True
        moves._action_done()
        transfer._refresh_state()
        self._log(_("Written off in %s", company.name), lines)


class IcReturnWizardLine(models.TransientModel):
    _name = 'ic.return.wizard.line'
    _description = 'Return or Write Off Transferred Goods Line'

    wizard_id = fields.Many2one('ic.return.wizard', required=True, ondelete='cascade')
    transfer_line_id = fields.Many2one('ic.stock.transfer.line', required=True, readonly=True, ondelete='cascade')
    product_id = fields.Many2one(related='transfer_line_id.product_id')
    uom_id = fields.Many2one(related='transfer_line_id.uom_id')
    qty_available = fields.Float(
        string='Available', digits='Product Unit', compute='_compute_qty_available', compute_sudo=True)
    quantity = fields.Float(digits='Product Unit')

    @api.depends('transfer_line_id', 'wizard_id.mode')
    def _compute_qty_available(self):
        for line in self:
            if line.wizard_id.mode == 'received':
                line.qty_available = line.transfer_line_id.qty_returnable
            else:
                line.qty_available = sum(
                    qty for _move, qty in line.wizard_id._get_open_receipts(line.transfer_line_id))
