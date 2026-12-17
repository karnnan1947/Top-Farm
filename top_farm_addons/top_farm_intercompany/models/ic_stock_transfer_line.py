from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError

from .ic_stock_transfer import GROUP_APPROVER, MARGIN_GROUPS

REQUEST_FIELDS = {'transfer_id', 'product_id', 'uom_id', 'qty_requested', 'lot_id'}


class IcStockTransferLine(models.Model):
    _name = 'ic.stock.transfer.line'
    _description = 'Inter-Company Stock Transfer Line'
    _order = 'transfer_id desc, id'
    _rec_name = 'product_id'

    transfer_id = fields.Many2one('ic.stock.transfer', required=True, ondelete='cascade', index=True)
    date = fields.Date(related='transfer_id.date', store=True)
    state = fields.Selection(related='transfer_id.state', store=True)
    is_return = fields.Boolean(related='transfer_id.is_return', store=True)
    source_company_id = fields.Many2one(related='transfer_id.source_company_id', store=True, index=True)
    dest_company_id = fields.Many2one(related='transfer_id.dest_company_id', store=True, index=True)
    source_unit_id = fields.Many2one(related='transfer_id.source_unit_id', store=True)
    dest_unit_id = fields.Many2one(related='transfer_id.dest_unit_id', store=True)
    currency_id = fields.Many2one(related='transfer_id.currency_id')

    product_id = fields.Many2one(
        'product.product', required=True, index=True, ondelete='restrict',
        domain="[('is_storable', '=', True), ('company_id', '=', False)]")
    product_categ_id = fields.Many2one(related='product_id.categ_id', store=True)
    uom_id = fields.Many2one(
        'uom.uom', string='Unit', required=True, precompute=True,
        compute='_compute_uom_id', store=True, readonly=False)
    lot_id = fields.Many2one(
        'stock.lot', string='Lot', domain="[('product_id', '=', product_id)]",
        help="Reserve this lot. Leave empty to let the removal strategy choose.")
    qty_requested = fields.Float(string='Requested', digits='Product Unit', required=True, default=1.0)
    qty_available = fields.Float(
        string='Available', digits='Product Unit', compute='_compute_qty_available', compute_sudo=True,
        help="Unreserved stock in the source location.")

    # Both per unit of the line, so that they can be compared
    actual_unit_cost = fields.Float(
        string='Actual Cost', digits='Product Price', compute='_compute_actual_unit_cost', store=True,
        help="Average cost in the source company; once dispatched, the cost the goods actually left at.")
    mgmt_unit_price = fields.Float(
        string='Transfer Price', digits='Product Price',
        compute='_compute_mgmt_unit_price', store=True, readonly=False, precompute=True,
        help="Management transfer price, for the management reports only. It is never posted in accounting.")

    move_ids = fields.One2many('stock.move', 'ic_transfer_line_id', string='Stock Moves')
    qty_dispatched = fields.Float(string='Dispatched', digits='Product Unit', compute='_compute_quantities', store=True)
    qty_received = fields.Float(string='Received', digits='Product Unit', compute='_compute_quantities', store=True)
    qty_transit_returned = fields.Float(
        string='Returned Unreceived', digits='Product Unit', compute='_compute_quantities', store=True)
    qty_written_off = fields.Float(
        string='Written Off', digits='Product Unit', compute='_compute_quantities', store=True)
    qty_in_transit = fields.Float(string='In Transit', digits='Product Unit', compute='_compute_quantities', store=True)

    origin_line_id = fields.Many2one(
        'ic.stock.transfer.line', string='Returned Line', readonly=True, copy=False, index='btree_not_null')
    return_line_ids = fields.One2many('ic.stock.transfer.line', 'origin_line_id', string='Return Lines')
    qty_returned = fields.Float(
        string='Returned', digits='Product Unit', compute='_compute_qty_returned', compute_sudo=True)
    qty_returnable = fields.Float(digits='Product Unit', compute='_compute_qty_returned', compute_sudo=True)

    actual_total_value = fields.Monetary(string='Actual Value', compute='_compute_values', store=True)
    mgmt_total_value = fields.Monetary(string='Management Value', compute='_compute_values', store=True)
    internal_margin = fields.Monetary(
        string='Internal Margin', compute='_compute_values', store=True, groups=MARGIN_GROUPS)

    # -------------------------------------------------------------------------
    # COMPUTES
    # -------------------------------------------------------------------------
    @api.depends('product_id')
    def _compute_uom_id(self):
        for line in self:
            line.uom_id = line.product_id.uom_id

    @api.depends('product_id', 'uom_id', 'lot_id', 'transfer_id.source_location_id')
    def _compute_qty_available(self):
        for line in self:
            product, location = line.product_id, line.transfer_id.source_location_id
            if not product or not location:
                line.qty_available = 0
                continue
            available = self.env['stock.quant']._get_available_quantity(product, location, lot_id=line.lot_id or None)
            line.qty_available = product.uom_id._compute_quantity(available, line.uom_id)

    @api.depends('product_id', 'uom_id', 'transfer_id.source_company_id', 'qty_dispatched', 'move_ids.ic_posted_value')
    def _compute_actual_unit_cost(self):
        for line in self:
            if line.qty_dispatched:
                line.actual_unit_cost = line._get_posted_value(('dispatch', 'internal')) / line.qty_dispatched
            else:
                product = line.product_id.sudo().with_company(line.transfer_id.source_company_id)
                line.actual_unit_cost = product.uom_id._compute_price(product.standard_price, line.uom_id) \
                    if product else 0

    def _refresh_actual_cost(self):
        """The average cost keeps moving while a request waits: show the approver the current one."""
        self.env.add_to_compute(self._fields['actual_unit_cost'], self)

    @api.depends('product_id', 'uom_id', 'origin_line_id', 'transfer_id.route_id')
    def _compute_mgmt_unit_price(self):
        for line in self:
            product, route = line.product_id.sudo(), line.transfer_id.route_id.sudo()
            if line.origin_line_id:
                line.mgmt_unit_price = line.origin_line_id.mgmt_unit_price
            elif product and route:
                cost = product.with_company(route.source_company_id).standard_price
                line.mgmt_unit_price = product.uom_id._compute_price(
                    route._get_transfer_price(product, cost), line.uom_id)
            else:
                line.mgmt_unit_price = 0

    @api.depends('move_ids.state', 'move_ids.quantity', 'move_ids.ic_role', 'uom_id')
    def _compute_quantities(self):
        for line in self:
            done = dict.fromkeys(('dispatch', 'receipt', 'internal', 'transit_return', 'write_off'), 0.0)
            for move in line.move_ids:
                if move.state == 'done' and move.ic_role in done:
                    done[move.ic_role] += move.uom_id._compute_quantity(move.quantity, line.uom_id, round=False)
            # A move within one company is dispatched and received at once
            line.qty_dispatched = done['dispatch'] + done['internal']
            line.qty_received = done['receipt'] + done['internal']
            line.qty_transit_returned = done['transit_return']
            line.qty_written_off = done['write_off']
            in_transit = done['dispatch'] - done['receipt'] - done['transit_return'] - done['write_off']
            line.qty_in_transit = line.uom_id.round(in_transit) if line.uom_id else in_transit

    def _get_return_quantities(self):
        """(really returned, returned or held by an open return) of a received line."""
        self.ensure_one()
        returned = held = 0.0
        for back in self.sudo().return_line_ids:
            sent = back.qty_dispatched - back.qty_transit_returned
            returned += sent
            # An open return holds all it asked for, a finished one only what went back
            held += sent if back.state in ('done', 'cancelled') else back.qty_requested
        return returned, held

    @api.depends('qty_received', 'return_line_ids.state', 'return_line_ids.qty_requested',
                 'return_line_ids.qty_dispatched', 'return_line_ids.qty_transit_returned')
    def _compute_qty_returned(self):
        for line in self:
            returned, held = line._get_return_quantities()
            line.qty_returned = returned
            line.qty_returnable = max(line.qty_received - held, 0)

    @api.depends('qty_requested', 'qty_dispatched', 'qty_transit_returned', 'actual_unit_cost', 'mgmt_unit_price',
                 'is_return', 'move_ids.ic_posted_value')
    def _compute_values(self):
        """Estimated on the requested quantity until dispatch, then net of what came back unreceived. A return is
        negative: it reverses the margin of the transfer it returns."""
        for line in self:
            currency = line.currency_id or self.env.company.currency_id
            if line.qty_dispatched:
                quantity = line.qty_dispatched - line.qty_transit_returned
                actual = line._get_posted_value(('dispatch', 'internal')) - line._get_posted_value(('transit_return',))
            else:
                quantity = line.qty_requested
                actual = quantity * line.actual_unit_cost
            sign = -1 if line.is_return else 1
            line.actual_total_value = sign * currency.round(actual)
            line.mgmt_total_value = sign * currency.round(quantity * line.mgmt_unit_price)
            line.internal_margin = line.mgmt_total_value - line.actual_total_value

    def _get_posted_value(self, roles):
        moves = self.sudo().move_ids.filtered(lambda m: m.state == 'done' and m.ic_role in roles)
        return sum(moves.mapped('ic_posted_value'))

    # -------------------------------------------------------------------------
    # CRUD
    # -------------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            for vals in vals_list:
                vals.pop('origin_line_id', None)
        lines = super().create(vals_list)
        if not self.env.su and any(line.transfer_id.state != 'draft' for line in lines):
            raise UserError(_("Products can only be added to a draft transfer."))
        return lines

    def write(self, vals):
        if not self.env.su:
            if 'origin_line_id' in vals:
                raise AccessError(_("The returned line cannot be changed."))
            locked = self.filtered(lambda line: line.transfer_id.state != 'draft')
            if locked and REQUEST_FIELDS & vals.keys():
                raise UserError(_("Only a draft transfer can be changed. Set it back to draft first."))
            if locked and 'mgmt_unit_price' in vals:
                if any(line.transfer_id.state != 'to_approve' for line in locked):
                    raise UserError(_("The transfer price is approved and can no longer change."))
                if not self.env.user.has_group(GROUP_APPROVER):
                    raise AccessError(_("Only a Transfer Approver can change the price of a submitted transfer."))
                if locked.origin_line_id:
                    raise UserError(_("A return always uses the transfer price of the original transfer."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_draft(self):
        if any(line.transfer_id.state not in ('draft', 'cancelled') for line in self):
            raise UserError(_("Products can only be removed from a draft transfer."))
