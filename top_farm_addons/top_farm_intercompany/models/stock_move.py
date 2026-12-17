from odoo import Command, fields, models, _
from odoo.exceptions import UserError, ValidationError

IC_ROLES = [
    ('dispatch', 'Dispatch'),
    ('receipt', 'Receipt'),
    ('internal', 'Transfer Within One Company'),
    ('transit_return', 'Return to Source'),
    ('write_off', 'Transit Write-Off'),
]
# Moves that take goods out of the inter-company transit, each tied to the dispatch that put them there
FROM_TRANSIT = ('receipt', 'transit_return', 'write_off')
# Not a movement: see _ic_keep_original_cost
MOVE_ROLES = IC_ROLES + [('cost_correction', 'Original Cost Adjustment')]


class StockMove(models.Model):
    _inherit = 'stock.move'

    ic_transfer_line_id = fields.Many2one(
        'ic.stock.transfer.line', string='Inter-Company Transfer Line', copy=False, readonly=True,
        index='btree_not_null', ondelete='restrict')
    ic_role = fields.Selection(MOVE_ROLES, string='Inter-Company Role', copy=False, readonly=True)
    ic_dispatch_move_id = fields.Many2one(
        'stock.move', string='Dispatched By', copy=False, readonly=True, index='btree_not_null',
        help="Dispatch move whose goods this move takes out of the inter-company transit.")
    ic_transit_move_ids = fields.One2many('stock.move', 'ic_dispatch_move_id')
    ic_posted_value = fields.Monetary(
        string='Transferred Value', currency_field='company_currency_id', copy=False, readonly=True,
        help="Actual value carried by this move when it was validated. Unlike the move's value, it never changes "
             "afterwards, so that both companies always post the same amount.")

    # -------------------------------------------------------------------------
    # KEEP THE LINK TO THE TRANSFER
    # -------------------------------------------------------------------------
    def _prepare_merge_moves_distinct_fields(self):
        return super()._prepare_merge_moves_distinct_fields() + ['ic_transfer_line_id', 'ic_role', 'ic_dispatch_move_id']

    def _prepare_move_split_vals(self, qty):
        vals = super()._prepare_move_split_vals(qty)
        if self.ic_role:
            vals.update(
                ic_transfer_line_id=self.ic_transfer_line_id.id,
                ic_role=self.ic_role,
                ic_dispatch_move_id=self.ic_dispatch_move_id.id)
        return vals

    def _ic_prepare_from_transit(self, quantity, uom):
        """Values of a move that takes `quantity` of this dispatch out of transit."""
        self.ensure_one()
        return {
            'product_id': self.product_id.id,
            'product_uom_qty': quantity,
            'uom_id': uom.id,
            'ic_transfer_line_id': self.ic_transfer_line_id.id,
            'ic_dispatch_move_id': self.id,
            'move_orig_ids': [Command.set(self.ids)],
        }

    # -------------------------------------------------------------------------
    # VALIDATION
    # -------------------------------------------------------------------------
    def _action_done(self, cancel_backorder=False):
        self.filtered('ic_role').sudo()._ic_check_before_done()
        moves = super()._action_done(cancel_backorder=cancel_backorder)
        done = moves.sudo().filtered(lambda move: move.state == 'done')
        for move in done.filtered('ic_role'):
            move.ic_posted_value = move._ic_get_value_to_freeze()
            if move.ic_role == 'dispatch' and move.ic_transfer_line_id.origin_line_id:
                move._ic_keep_original_cost()
        self.env['ic.mgmt.cost.ledger'].sudo()._record_moves(done)
        return moves

    def _ic_check_before_done(self):
        """The quantities and places the approval and the transit balance rely on."""
        transit = self.env['ic.stock.transfer']._get_transit_location()
        leaving = {}
        for move in self:
            if move.state in ('done', 'cancel') or not move.picked or move.uom_id.compare(move.quantity, 0) <= 0:
                continue
            line = move.ic_transfer_line_id
            transfer = line.transfer_id
            product = move.product_id
            lines = move.move_line_ids
            quantity = move.uom_id._compute_quantity(move.quantity, product.uom_id)

            if move.ic_role in FROM_TRANSIT:
                dispatch = move.ic_dispatch_move_id
                taken = sum((dispatch.ic_transit_move_ids - move).filtered(
                    lambda m: m.state == 'done').mapped('quantity_product_uom'))
                if product.uom_id.compare(taken + quantity, dispatch.quantity_product_uom) > 0:
                    raise ValidationError(_(
                        "%(product)s: %(transfer)s only has %(qty)s %(uom)s left in transit. More cannot be received "
                        "than was dispatched.", product=product.display_name, transfer=transfer.name,
                        qty=product.uom_id.round(dispatch.quantity_product_uom - taken), uom=product.uom_id.name))
                if lines.location_id - transit:
                    raise ValidationError(_("%s must be received from the inter-company transit.", transfer.name))
                if move.ic_role == 'receipt' and any(
                        location.company_id != transfer.dest_company_id or location.usage != 'internal'
                        for location in lines.location_dest_id):
                    raise ValidationError(_("%(transfer)s must be received into a stock location of %(company)s.",
                                            transfer=transfer.name, company=transfer.dest_company_id.name))
                continue

            key = (line, 'qty')
            leaving[key] = leaving.get(key, 0) + move.uom_id._compute_quantity(move.quantity, line.uom_id, round=False)
            if line.uom_id.compare(line.qty_dispatched + leaving[key], line.qty_requested) > 0:
                raise ValidationError(_(
                    "%(product)s: only %(qty)s %(uom)s were approved on %(transfer)s.", product=product.display_name,
                    qty=line.qty_requested, uom=line.uom_id.name, transfer=transfer.name))
            if move.ic_role == 'dispatch' and lines.location_dest_id != transit:
                raise ValidationError(_("%s must be dispatched to the inter-company transit.", transfer.name))
            if any(location.company_id != transfer.source_company_id for location in lines.location_id):
                raise ValidationError(_("%(transfer)s must be dispatched from %(company)s.",
                                        transfer=transfer.name, company=transfer.source_company_id.name))
            for (location, lot), group in lines.grouped(lambda ml: (ml.location_id, ml.lot_id)).items():
                key = (product, location, lot)
                leaving[key] = leaving.get(key, 0) + sum(group.mapped('quantity_product_uom'))
                on_hand = sum(self.env['stock.quant']._gather(
                    product, location, lot_id=lot or None, strict=True).mapped('quantity'))
                if product.uom_id.compare(leaving[key], on_hand) > 0:
                    raise ValidationError(_(
                        "%(product)s: only %(qty)s %(uom)s on hand in %(location)s.", product=product.display_name,
                        qty=on_hand, uom=product.uom_id.name, location=location.display_name))
            if move.ic_role == 'dispatch':
                # A shared lot travels with the goods and keeps its expiry date and history
                lines.lot_id.filtered('company_id').company_id = False

    # -------------------------------------------------------------------------
    # VALUATION
    # -------------------------------------------------------------------------
    def _ic_share_of(self, total, siblings, whole):
        """Share of `total` for this move's quantity out of `whole`, after its done `siblings`. Rounding the running
        total instead of each share makes the shares add up to `total` exactly, to the last cent."""
        self.ensure_one()
        round_ = self.company_currency_id.round
        before = sum(move.quantity_product_uom for move in siblings
                     if move != self and move.state == 'done' and (move.date, move.id) < (self.date, self.id))
        if not whole:
            return 0
        return round_(total * (before + self.quantity_product_uom) / whole) - round_(total * before / whole)

    def _ic_share_of_dispatch(self, total):
        dispatch = self.sudo().ic_dispatch_move_id
        return self._ic_share_of(total, dispatch.ic_transit_move_ids, dispatch.quantity_product_uom)

    def _ic_share_of_original(self, total):
        """Share of something the original transfer delivered, for a return leaving the company that received it."""
        origin = self.sudo().ic_transfer_line_id.origin_line_id
        received = origin.move_ids.filtered(lambda m: m.state == 'done' and m.ic_role in ('receipt', 'internal'))
        siblings = origin.return_line_ids.move_ids.filtered(lambda m: m.ic_role in ('dispatch', 'internal'))
        return self._ic_share_of(total, siblings, sum(received.mapped('quantity_product_uom')))

    def _ic_get_original_value(self):
        origin = self.sudo().ic_transfer_line_id.origin_line_id
        return self._ic_share_of_original(origin._get_posted_value(('receipt', 'internal')))

    def _ic_get_value_to_freeze(self):
        self.ensure_one()
        if self.ic_role in FROM_TRANSIT:
            return self._ic_share_of_dispatch(self.sudo().ic_dispatch_move_id.ic_posted_value)
        if self.ic_transfer_line_id.origin_line_id and not self.product_id.lot_valuated:
            return self._ic_get_original_value()
        if self.ic_role == 'dispatch':
            return abs(self.value)
        # Within one company Odoo does not value the move
        cost = self.product_id.with_company(self.company_id).standard_price
        return self.company_currency_id.round(cost * self.quantity_product_uom)

    def _get_value_from_previous_company(self, quantity):
        """Odoo copies the live value of the dispatch. A vendor bill or landed cost posted while the goods travel
        changes that value after the source has posted its entry, and the transit account would never clear: use
        the amount that was posted."""
        if self.ic_role in FROM_TRANSIT:
            return {
                'value': self._ic_share_of_dispatch(self.sudo().ic_dispatch_move_id.ic_posted_value),
                'quantity': quantity,
                'description': _("Actual cost carried over by %s", self.sudo().ic_transfer_line_id.transfer_id.name),
            }
        return super()._get_value_from_previous_company(quantity)

    def _get_value(self, forced_std_price=False, ignore_manual_update=False):
        if self.ic_role == 'cost_correction':
            return self.value
        return super()._get_value(forced_std_price=forced_std_price, ignore_manual_update=ignore_manual_update)

    def _ic_keep_original_cost(self):
        """Returned goods leave at the cost they came in with, while Odoo takes them out at the current average. The
        difference stays in the remaining stock, whose average becomes what it would be had they never come.

        It is recorded as an incoming move without quantity, so that Odoo applies it at the right place each time it
        replays the average cost. A cost update (product.value) would round the average to the cent and hide the
        vendor bills of earlier receipts from later replays."""
        self.ensure_one()
        product = self.product_id.with_context(allowed_company_ids=self.company_id.ids)
        if product.lot_valuated:
            return  # the lot carries its own cost
        if product.uom_id.compare(product._with_valuation_context().qty_available, 0) <= 0:
            return  # nothing left to carry it
        transit = self.env['ic.stock.transfer']._get_transit_location()
        reference = _("%s (original cost adjustment)", self.reference)
        correction = self.env['stock.move'].with_company(self.company_id).create({
            'product_id': product.id,
            'uom_id': product.uom_id.id,
            'product_uom_qty': 0,
            'company_id': self.company_id.id,
            'location_id': transit.id,
            'location_dest_id': self.location_id.id,
            'date': self.date,
            'reference': reference,
            'origin': self.origin,
            'ic_role': 'cost_correction',
            'ic_transfer_line_id': self.ic_transfer_line_id.id,
            'ic_dispatch_move_id': self.id,
            'move_line_ids': [Command.create({
                'product_id': product.id, 'uom_id': product.uom_id.id, 'quantity': 0, 'picked': True,
                'company_id': self.company_id.id, 'location_id': transit.id, 'location_dest_id': self.location_id.id})],
        })
        correction.write({'state': 'done', 'value': abs(self.value) - self.ic_posted_value})
        product._update_standard_price()

    def _set_value(self, recompute_date=None, skip_check=False):
        res = super()._set_value(recompute_date=recompute_date, skip_check=skip_check)
        if not skip_check:
            # A bill or landed cost on an earlier receipt changes what past returns left in the remaining stock
            for company, moves in self.filtered('is_in').grouped('company_id').items():
                moves.product_id.with_company(company)._ic_refresh_cost_corrections(min(moves.mapped('date')))
        return res

    # -------------------------------------------------------------------------
    # JOURNAL ENTRIES
    # -------------------------------------------------------------------------
    def _should_create_account_move(self):
        if self.ic_role == 'write_off':
            # Transit to loss: no company owns either end, so Odoo would post nothing and transit would stay open
            return not self.uom_id.is_zero(self.quantity)
        return super()._should_create_account_move()

    def _get_account_move_line_vals(self):
        if not self.ic_role:
            return super()._get_account_move_line_vals()
        line = self.sudo().ic_transfer_line_id
        value = self._ic_get_value_to_freeze()
        if self.ic_role == 'write_off':
            unit = self._ic_get_loss_unit()
            common = {'product_id': self.product_id.id}
            vals_list = [
                {**common, 'account_id': self.location_id.valuation_account_id.id, 'debit': 0, 'credit': value},
                {**common, 'account_id': self.company_id.ic_transit_loss_account_id.id, 'debit': value, 'credit': 0,
                 'analytic_distribution': {str(unit.id): 100} if unit else False},
            ]
        else:
            vals_list = super()._get_account_move_line_vals()
            for vals in vals_list:
                vals.update({side: value for side in ('debit', 'credit') if vals[side]})
        # Readable from the general ledger of the transit account: which transfer, what and how much
        label = f"{line.transfer_id.name} - {self.product_id.display_name} - {self.quantity:g} {self.uom_id.name}"
        for vals in vals_list:
            vals['name'] = label
        return vals_list

    def _ic_get_loss_unit(self):
        transfer = self.sudo().ic_transfer_line_id.transfer_id
        return transfer.source_unit_id if self.company_id == transfer.source_company_id else transfer.dest_unit_id

    # -------------------------------------------------------------------------
    # SAFEGUARDS
    # -------------------------------------------------------------------------
    def _action_cancel(self):
        if not self.env.context.get('ic_allow_cancel'):
            stuck = self.filtered(lambda move: move.ic_role in FROM_TRANSIT and move.state not in ('done', 'cancel')
                                  and not move.uom_id.is_zero(move.product_uom_qty))
            if stuck:
                raise UserError(_(
                    "The goods of %s have left the source and cannot stay in transit. Open the transfer and return "
                    "them to the source or write them off.",
                    ", ".join(stuck.sudo().ic_transfer_line_id.transfer_id.mapped('name'))))
        transfers = self.sudo().ic_transfer_line_id.transfer_id
        res = super()._action_cancel()
        transfers._refresh_state()
        return res

    def _ic_check_not_done(self):
        done = self.sudo().filtered(lambda move: move.ic_role and move.state == 'done')
        if done:
            raise UserError(_(
                "%s is posted in both companies and can no longer be changed. Use a return transfer.",
                ", ".join(done.ic_transfer_line_id.transfer_id.mapped('name'))))

    def _action_reset_to_progress(self):
        self._ic_check_not_done()
        return super()._action_reset_to_progress()

    def _action_reset_to_draft(self):
        self._ic_check_not_done()
        return super()._action_reset_to_draft()
