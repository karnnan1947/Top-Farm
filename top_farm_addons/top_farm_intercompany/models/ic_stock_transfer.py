from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

GROUP_APPROVER = 'top_farm_intercompany.group_ic_approver'
MARGIN_GROUPS = f'{GROUP_APPROVER},top_farm_intercompany.group_ic_management'

# Written by the workflow only: if these could be set through the interface or RPC, a user could approve their own
# transfer by writing the state.
WORKFLOW_FIELDS = {'name', 'state', 'requested_by_id', 'approved_by_id', 'approved_date', 'is_return',
                   'origin_transfer_id', 'return_reason'}


class IcStockTransfer(models.Model):
    _name = 'ic.stock.transfer'
    _description = 'Inter-Company Stock Transfer'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'date desc, id desc'

    name = fields.Char(default='/', readonly=True, copy=False, index='trigram')
    date = fields.Date(required=True, default=fields.Date.context_today, copy=False, tracking=True)
    route_id = fields.Many2one(
        'ic.transfer.route', string='Route', required=True, index=True, tracking=True, ondelete='restrict')
    transfer_type = fields.Selection(
        [('cross_company', 'Between Companies / Branches'), ('intra_company', 'Within One Company')],
        compute='_compute_from_route', store=True)

    source_company_id = fields.Many2one(
        'res.company', string='From Company', compute='_compute_from_route', store=True, index=True)
    source_warehouse_id = fields.Many2one(
        'stock.warehouse', string='From Warehouse', compute='_compute_from_route', store=True)
    source_location_id = fields.Many2one(
        'stock.location', string='From Location', compute='_compute_source_location_id', store=True, readonly=False,
        domain="[('usage', '=', 'internal'), ('warehouse_id', '=', source_warehouse_id)]")
    source_unit_id = fields.Many2one(
        'account.analytic.account', string='From Business Unit', compute='_compute_units', store=True)
    dest_company_id = fields.Many2one(
        'res.company', string='To Company', compute='_compute_from_route', store=True, index=True)
    dest_warehouse_id = fields.Many2one(
        'stock.warehouse', string='To Warehouse', compute='_compute_from_route', store=True)
    dest_location_id = fields.Many2one(
        'stock.location', string='To Location', compute='_compute_dest_location_id', store=True, readonly=False,
        domain="[('usage', '=', 'internal'), ('warehouse_id', '=', dest_warehouse_id)]")
    dest_unit_id = fields.Many2one(
        'account.analytic.account', string='To Business Unit', compute='_compute_units', store=True)

    state = fields.Selection([
        ('draft', 'Draft'),
        ('to_approve', 'To Approve'),
        ('approved', 'Approved'),
        ('in_transit', 'In Transit'),
        ('partial', 'Partially Received'),
        ('done', 'Done'),
        ('cancelled', 'Cancelled'),
    ], string='Status', default='draft', required=True, readonly=True, copy=False, index=True, tracking=True)
    requested_by_id = fields.Many2one('res.users', string='Requested By', readonly=True, copy=False)
    approved_by_id = fields.Many2one('res.users', string='Approved By', readonly=True, copy=False, tracking=True)
    approved_date = fields.Datetime(string='Approved On', readonly=True, copy=False)

    is_return = fields.Boolean(string='Return', readonly=True, copy=False)
    origin_transfer_id = fields.Many2one(
        'ic.stock.transfer', string='Return Of', readonly=True, copy=False, index='btree_not_null')
    return_transfer_ids = fields.One2many('ic.stock.transfer', 'origin_transfer_id', string='Returns')
    return_count = fields.Integer(compute='_compute_counts', compute_sudo=True)
    return_reason = fields.Char(readonly=True, copy=False)
    note = fields.Text()

    line_ids = fields.One2many('ic.stock.transfer.line', 'transfer_id', string='Products', copy=True)
    picking_ids = fields.One2many('stock.picking', 'ic_transfer_id', string='Stock Operations')
    dispatch_count = fields.Integer(compute='_compute_counts', compute_sudo=True)
    receipt_count = fields.Integer(compute='_compute_counts', compute_sudo=True)
    entry_count = fields.Integer(compute='_compute_counts', compute_sudo=True)

    currency_id = fields.Many2one(related='source_company_id.currency_id')
    total_actual_value = fields.Monetary(string='Actual Value', compute='_compute_totals', store=True)
    total_mgmt_value = fields.Monetary(string='Management Value', compute='_compute_totals', store=True)
    total_internal_margin = fields.Monetary(
        string='Internal Margin', compute='_compute_totals', store=True, groups=MARGIN_GROUPS)
    has_in_transit = fields.Boolean(compute='_compute_flags', compute_sudo=True)
    has_returnable = fields.Boolean(compute='_compute_flags', compute_sudo=True)

    # -------------------------------------------------------------------------
    # COMPUTES
    # -------------------------------------------------------------------------
    @api.depends('route_id', 'is_return')
    def _compute_from_route(self):
        # Copied, not related: changing a route later must not rewrite past transfers
        for transfer in self:
            route = transfer.route_id
            source, dest = ('dest', 'source') if transfer.is_return else ('source', 'dest')
            for field in ('company_id', 'warehouse_id'):
                transfer[f'source_{field}'] = route[f'{source}_{field}']
                transfer[f'dest_{field}'] = route[f'{dest}_{field}']
            transfer.transfer_type = route.transfer_type

    # The locations are editable: one method each, as Odoo skips a whole method when one of its fields is given
    @api.depends('route_id', 'is_return')
    def _compute_source_location_id(self):
        for transfer in self:
            route = transfer.route_id
            transfer.source_location_id = route.dest_location_id if transfer.is_return else route.source_location_id

    @api.depends('route_id', 'is_return')
    def _compute_dest_location_id(self):
        for transfer in self:
            route = transfer.route_id
            transfer.dest_location_id = route.source_location_id if transfer.is_return else route.dest_location_id

    @api.depends('source_location_id', 'dest_location_id')
    def _compute_units(self):
        for transfer in self:
            transfer.source_unit_id = transfer.source_location_id.ic_effective_unit_id
            transfer.dest_unit_id = transfer.dest_location_id.ic_effective_unit_id

    @api.depends('line_ids.actual_total_value', 'line_ids.mgmt_total_value')
    def _compute_totals(self):
        for transfer in self:
            transfer.total_actual_value = sum(transfer.line_ids.mapped('actual_total_value'))
            transfer.total_mgmt_value = sum(transfer.line_ids.mapped('mgmt_total_value'))
            transfer.total_internal_margin = transfer.total_mgmt_value - transfer.total_actual_value

    def _compute_counts(self):
        for transfer in self:
            pickings = transfer.picking_ids
            transfer.dispatch_count = len(pickings.filtered(lambda p: p.ic_role in ('dispatch', 'internal')))
            transfer.receipt_count = len(pickings.filtered(lambda p: p.ic_role in ('receipt', 'transit_return')))
            transfer.entry_count = len(transfer.line_ids.move_ids.account_move_id)
            transfer.return_count = len(transfer.return_transfer_ids)

    @api.depends('is_return', 'line_ids.qty_in_transit', 'line_ids.qty_returnable')
    def _compute_flags(self):
        for transfer in self:
            lines = transfer.line_ids.filtered('uom_id')
            transfer.has_in_transit = any(line.uom_id.compare(line.qty_in_transit, 0) > 0 for line in lines)
            transfer.has_returnable = not transfer.is_return and any(
                line.uom_id.compare(line.qty_returnable, 0) > 0 for line in lines)

    # -------------------------------------------------------------------------
    # CRUD
    # -------------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not self.env.su:
                for field in WORKFLOW_FIELDS & vals.keys():
                    vals.pop(field)
            if vals.get('name', '/') == '/':
                vals['name'] = self.env['ir.sequence'].sudo().next_by_code(
                    'ic.stock.transfer', sequence_date=vals.get('date')) or '/'
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su:
            if WORKFLOW_FIELDS & vals.keys():
                raise AccessError(_("The status and approval of a transfer only change through its buttons."))
            if {'date', 'route_id', 'source_location_id', 'dest_location_id'} & vals.keys() \
                    and any(transfer.state != 'draft' for transfer in self):
                raise UserError(_("Only a draft transfer can be changed. Set it back to draft first."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_processed(self):
        if any(transfer.state not in ('draft', 'cancelled') or transfer.sudo().picking_ids for transfer in self):
            raise UserError(_("Only a draft transfer can be deleted. Cancel it instead, to keep the audit trail."))

    # -------------------------------------------------------------------------
    # WORKFLOW
    # -------------------------------------------------------------------------
    def action_submit(self):
        for transfer in self:
            if transfer.state != 'draft':
                raise UserError(_("%s has already been submitted.", transfer.name))
            transfer = transfer.sudo()
            transfer._check_ready()
            transfer.line_ids._refresh_actual_cost()
            transfer.write({'state': 'to_approve', 'requested_by_id': self.env.user.id})
        return True

    def action_approve(self):
        if not self.env.user.has_group(GROUP_APPROVER):
            raise AccessError(_("Only a Transfer Approver can approve a transfer price."))
        for transfer in self:
            if transfer.state != 'to_approve':
                raise UserError(_("%s is not waiting for approval.", transfer.name))
            transfer = transfer.sudo()
            # The supplying unit owns the price; on a return that is the unit the goods go back to
            supplier = transfer.dest_company_id if transfer.is_return else transfer.source_company_id
            if supplier not in self.env.user.company_ids:
                raise AccessError(_("The transfer price of %(transfer)s is approved by %(company)s.",
                                    transfer=transfer.name, company=supplier.name))
            transfer._check_ready()
            transfer.line_ids._refresh_actual_cost()
            transfer.write({
                'state': 'approved', 'approved_by_id': self.env.user.id, 'approved_date': fields.Datetime.now()})
            transfer.message_post(body=_(
                "Transfer price approved by %(user)s: %(prices)s",
                user=self.env.user.name,
                prices=", ".join(
                    f"{line.product_id.display_name} {line.currency_id.format(line.mgmt_unit_price)}/{line.uom_id.name}"
                    for line in transfer.line_ids)))
            transfer._create_dispatch()
        return True

    def action_back_to_draft(self):
        for transfer in self:
            if transfer.state != 'to_approve':
                raise UserError(_("Only a transfer waiting for approval can be set back to draft."))
            if transfer.is_return:
                raise UserError(_("A return cannot be edited. Cancel it and start a new one."))
            transfer.sudo().state = 'draft'
        return True

    def action_cancel(self):
        for transfer in self:
            if transfer.state not in ('draft', 'to_approve', 'approved'):
                raise UserError(_(
                    "%s has already been dispatched. Return the goods instead of cancelling.", transfer.name))
            transfer = transfer.sudo()
            transfer.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel')).action_cancel()
            transfer.state = 'cancelled'
        return True

    def _check_ready(self):
        """Everything that must hold for the ledgers to be right, reported in one go."""
        self.ensure_one()
        if not self.line_ids:
            raise UserError(_("Add at least one product to %s.", self.name))
        errors = []
        for line in self.line_ids:
            name = line.product_id.display_name
            if line.uom_id.compare(line.qty_requested, 0) <= 0:
                errors.append(_("%s: the quantity must be positive.", name))
            if line.mgmt_unit_price <= 0:
                errors.append(_("%s: the transfer price must be positive.", name))
            origin = line.origin_line_id
            if origin and line.uom_id.compare(origin._get_return_quantities()[1], origin.qty_received) > 0:
                errors.append(_("%s: more is being returned than was received.", name))
        for company, location, warehouse in (
            (self.source_company_id, self.source_location_id, self.source_warehouse_id),
            (self.dest_company_id, self.dest_location_id, self.dest_warehouse_id),
        ):
            if location.usage != 'internal' or location.warehouse_id != warehouse or location.company_id != company:
                errors.append(_("%(location)s is not a stock location of %(warehouse)s.",
                                location=location.display_name, warehouse=warehouse.display_name))
        if not self.source_unit_id or not self.dest_unit_id or self.source_unit_id == self.dest_unit_id:
            errors.append(_("The source and destination must belong to two different business units."))
        if self.transfer_type == 'cross_company':
            errors += self._get_accounting_errors()
        if errors:
            raise ValidationError("\n".join(errors))

    def _get_accounting_errors(self):
        self.ensure_one()
        errors = []
        companies = self.source_company_id | self.dest_company_id
        transit = self._get_transit_location()
        account = transit.valuation_account_id
        if not transit.active or not account:
            errors.append(_("Set the Inter-Company Stock Transit account in the settings."))
        elif account.account_type != 'asset_current':
            errors.append(_("The transit account %s must be a current asset account.", account.display_name))
        if len(companies.currency_id) > 1:
            errors.append(_("Both companies must use the same currency: the cost is carried over as is."))
        for company in companies:
            if account and not company._ic_can_use_account(account):
                errors.append(_("The transit account %(account)s is not shared with %(company)s.",
                                account=account.display_name, company=company.name))
            if not company.account_stock_journal_id:
                errors.append(_("%s has no stock journal.", company.name))
        for product in self.line_ids.product_id:
            if product.company_id:
                errors.append(_("%(product)s belongs to %(company)s only. Clear its company to share it.",
                                product=product.display_name, company=product.company_id.name))
            for company in companies:
                local = product.with_company(company)
                if local.cost_method != 'average' or local.valuation != 'real_time':
                    errors.append(_(
                        "%(product)s: its category must use Average Cost (AVCO) and Perpetual valuation in %(company)s.",
                        product=product.display_name, company=company.name))
                elif not local._get_product_accounts()['stock_valuation']:
                    errors.append(_("%(product)s has no stock valuation account in %(company)s.",
                                    product=product.display_name, company=company.name))
        return errors

    @api.model
    def _get_transit_location(self):
        return self.env.ref('stock.stock_location_inter_company').sudo()

    # -------------------------------------------------------------------------
    # STOCK OPERATIONS (sudo: each side acts in a company the other side cannot access)
    # -------------------------------------------------------------------------
    def _create_picking(self, role, company, picking_type, location, location_dest, move_vals_list):
        """One confirmed picking of this transfer, in `company`."""
        self.ensure_one()
        other = self.dest_company_id if company == self.source_company_id else self.source_company_id
        picking = self.env['stock.picking'].sudo().with_company(company).create({
            'picking_type_id': picking_type.id,
            'location_id': location.id,
            'location_dest_id': location_dest.id,
            'origin': self.name,
            'partner_id': other.partner_id.id if other != company else False,
            'ic_transfer_id': self.id,
            'ic_role': role,
            'move_ids': [fields.Command.create({
                'company_id': company.id,
                'picking_type_id': picking_type.id,
                'location_id': location.id,
                'location_dest_id': location_dest.id,
                'origin': self.name,
                'ic_role': role,
                **vals,
            }) for vals in move_vals_list],
        })
        picking.action_confirm()
        return picking

    def _create_dispatch(self):
        self.ensure_one()
        cross = self.transfer_type == 'cross_company'
        warehouse = self.source_warehouse_id
        picking = self._create_picking(
            role='dispatch' if cross else 'internal',
            company=self.source_company_id,
            picking_type=warehouse.out_type_id if cross else warehouse.int_type_id,
            location=self.source_location_id,
            location_dest=self._get_transit_location() if cross else self.dest_location_id,
            move_vals_list=[{
                'product_id': line.product_id.id,
                'product_uom_qty': line.qty_requested,
                'uom_id': line.uom_id.id,
                'ic_transfer_line_id': line.id,
            } for line in self.line_ids])
        # Requested lots first, or another line could reserve them
        picking.move_ids._do_unreserve()
        for move in picking.move_ids:
            if lot := move.ic_transfer_line_id.lot_id:
                move._update_reserved_quantity(move.product_qty, move.location_id, lot_id=lot, strict=False)
        picking.move_ids.filtered(lambda m: not m.ic_transfer_line_id.lot_id)._action_assign()
        picking.move_ids._recompute_state()
        return picking

    def _create_receipt(self, dispatch):
        """The destination's side of a validated dispatch, for exactly the quantities that left."""
        self.ensure_one()
        moves = dispatch.move_ids.filtered(lambda m: m.state == 'done' and m.ic_role == 'dispatch')
        if not moves:
            return self.env['stock.picking']
        receipt = self._create_picking(
            role='receipt',
            company=self.dest_company_id,
            picking_type=self.dest_warehouse_id.in_type_id,
            location=self._get_transit_location(),
            location_dest=self.dest_location_id,
            move_vals_list=[move._ic_prepare_from_transit(move.quantity, move.uom_id) for move in moves])
        receipt.action_assign()
        if self.route_id.auto_receive:
            receipt.move_ids.picked = True
            receipt._action_done()
        return receipt

    def _refresh_state(self):
        """Derive the status from what physically happened, whoever validated or cancelled the pickings."""
        for transfer in self.sudo():
            if transfer.state in ('draft', 'to_approve', 'cancelled'):
                continue
            lines = transfer.line_ids
            moves = lines.move_ids
            done_roles = set(moves.filtered(lambda m: m.state == 'done').mapped('ic_role'))
            waiting = any(move.ic_role in ('dispatch', 'internal') and move.state not in ('done', 'cancel')
                          for move in moves)
            in_transit = any(line.uom_id.compare(line.qty_in_transit, 0) > 0 for line in lines)
            if not done_roles & {'dispatch', 'internal'}:
                state = 'approved' if waiting else 'cancelled'
            elif in_transit:
                state = 'partial' if done_roles & {'receipt', 'transit_return', 'write_off'} else 'in_transit'
            elif waiting:
                state = 'partial'
            else:
                # Everything dispatched came straight back: nothing was transferred
                state = 'done' if done_roles & {'receipt', 'write_off', 'internal'} else 'cancelled'
            if transfer.state != state:
                transfer.state = state

    # -------------------------------------------------------------------------
    # BUTTONS
    # -------------------------------------------------------------------------
    def _action_open(self, name, model, domain, **extra):
        return {
            'type': 'ir.actions.act_window',
            'name': name,
            'res_model': model,
            'view_mode': 'list,form',
            'domain': domain,
            'context': {'create': False},
            **extra,
        }

    def _get_other_side_help(self, company):
        return Markup("<p>%s</p>") % _("These operations belong to %s and are processed by its users.", company.name)

    def action_view_dispatches(self):
        self.ensure_one()
        return self._action_open(_("Dispatches"), 'stock.picking', [
            ('ic_transfer_id', '=', self.id), ('ic_role', 'in', ['dispatch', 'internal'])],
            help=self._get_other_side_help(self.source_company_id))

    def action_view_receipts(self):
        self.ensure_one()
        return self._action_open(_("Receipts"), 'stock.picking', [
            ('ic_transfer_id', '=', self.id), ('ic_role', 'in', ['receipt', 'transit_return'])],
            help=self._get_other_side_help(self.dest_company_id))

    def action_view_returns(self):
        self.ensure_one()
        return self._action_open(_("Returns"), 'ic.stock.transfer', [('origin_transfer_id', '=', self.id)])

    def action_view_entries(self):
        self.ensure_one()
        entries = self.sudo().line_ids.move_ids.account_move_id
        return self._action_open(_("Journal Entries"), 'account.move', [('id', 'in', entries.ids)])

    def _action_wizard(self, mode, name):
        self.ensure_one()
        wizard = self.env['ic.return.wizard'].create({'transfer_id': self.id, 'mode': mode})
        return {
            'type': 'ir.actions.act_window',
            'name': name,
            'res_model': 'ic.return.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_return_received(self):
        return self._action_wizard('received', _("Return Received Goods"))

    def action_return_transit(self):
        return self._action_wizard('transit', _("Return Unreceived Goods to Source"))

    def action_write_off(self):
        return self._action_wizard('write_off', _("Write Off Transit Shortage"))
