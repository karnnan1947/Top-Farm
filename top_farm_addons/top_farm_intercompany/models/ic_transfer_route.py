from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class IcTransferRoute(models.Model):
    """An authorized supply line between two business units, with its default transfer pricing.

    The route also lets a user of one company request goods to or from a warehouse of the other company without
    having any access to that company's records.
    """
    _name = 'ic.transfer.route'
    _description = 'Inter-Company Transfer Route'
    _inherit = ['mail.thread']
    _order = 'sequence, id'

    name = fields.Char(compute='_compute_name', store=True, readonly=False, required=True, precompute=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)

    source_company_id = fields.Many2one(
        'res.company', string='From Company', required=True, default=lambda self: self.env.company, tracking=True)
    source_warehouse_id = fields.Many2one(
        'stock.warehouse', string='From Warehouse', required=True, tracking=True,
        domain="[('company_id', '=', source_company_id)]")
    source_location_id = fields.Many2one(
        'stock.location', string='From Location', required=True, precompute=True,
        compute='_compute_source_location_id', store=True, readonly=False, tracking=True,
        domain="[('usage', '=', 'internal'), ('warehouse_id', '=', source_warehouse_id)]")
    source_unit_id = fields.Many2one(
        'account.analytic.account', string='From Business Unit',
        related='source_location_id.ic_effective_unit_id', store=True)

    dest_company_id = fields.Many2one('res.company', string='To Company', required=True, tracking=True)
    dest_warehouse_id = fields.Many2one(
        'stock.warehouse', string='To Warehouse', required=True, tracking=True,
        domain="[('company_id', '=', dest_company_id)]")
    dest_location_id = fields.Many2one(
        'stock.location', string='To Location', required=True, precompute=True,
        compute='_compute_dest_location_id', store=True, readonly=False, tracking=True,
        domain="[('usage', '=', 'internal'), ('warehouse_id', '=', dest_warehouse_id)]")
    dest_unit_id = fields.Many2one(
        'account.analytic.account', string='To Business Unit',
        related='dest_location_id.ic_effective_unit_id', store=True)

    transfer_type = fields.Selection(
        [('cross_company', 'Between Companies / Branches'), ('intra_company', 'Within One Company')],
        compute='_compute_transfer_type', store=True)
    auto_receive = fields.Boolean(
        string='Receive Automatically', tracking=True,
        help="The goods are received as soon as they are dispatched. For warehouses in the same compound.")
    price_rule_ids = fields.One2many('ic.transfer.price.rule', 'route_id', string='Transfer Prices', copy=True)

    @api.depends('source_warehouse_id', 'dest_warehouse_id')
    def _compute_name(self):
        for route in self:
            if route.source_warehouse_id and route.dest_warehouse_id:
                route.name = f"{route.source_warehouse_id.name} → {route.dest_warehouse_id.name}"
            else:
                route.name = route.name or _("New Route")

    @api.depends('source_warehouse_id')
    def _compute_source_location_id(self):
        for route in self:
            route.source_location_id = route.source_warehouse_id.lot_stock_id

    @api.depends('dest_warehouse_id')
    def _compute_dest_location_id(self):
        for route in self:
            route.dest_location_id = route.dest_warehouse_id.lot_stock_id

    @api.depends('source_company_id', 'dest_company_id')
    def _compute_transfer_type(self):
        for route in self:
            same = route.source_company_id == route.dest_company_id
            route.transfer_type = 'intra_company' if same else 'cross_company'

    @api.constrains('source_company_id', 'source_warehouse_id', 'source_location_id',
                    'dest_company_id', 'dest_warehouse_id', 'dest_location_id')
    def _check_route(self):
        for route in self.sudo():
            for company, warehouse, location in (
                (route.source_company_id, route.source_warehouse_id, route.source_location_id),
                (route.dest_company_id, route.dest_warehouse_id, route.dest_location_id),
            ):
                if warehouse.company_id != company:
                    raise ValidationError(_("Warehouse %(warehouse)s does not belong to %(company)s.",
                                            warehouse=warehouse.name, company=company.name))
                if location.usage != 'internal' or location.warehouse_id != warehouse:
                    raise ValidationError(_("%(location)s is not a stock location of warehouse %(warehouse)s.",
                                            location=location.display_name, warehouse=warehouse.name))
                if not location.ic_effective_unit_id:
                    raise ValidationError(_("Set a business unit on warehouse %s first.", warehouse.name))
            if route.source_unit_id == route.dest_unit_id:
                raise ValidationError(_(
                    "Both ends of the route belong to %s. A transfer price only makes sense between two different "
                    "business units; use a normal internal transfer.", route.source_unit_id.name))

    def _get_transfer_price(self, product, actual_cost):
        """Default management price per product unit of measure; the actual cost when no rule applies."""
        self.ensure_one()
        categories = [int(pid) for pid in (product.categ_id.parent_path or '').split('/') if pid]

        def specificity(rule):
            if rule.applied_on == 'product':
                return len(categories) + 1
            return categories.index(rule.categ_id.id) + 1 if rule.applied_on == 'category' else 0

        rules = self.price_rule_ids.filtered(lambda rule: (
            rule.applied_on == 'all'
            or rule.applied_on == 'product' and rule.product_id == product
            or rule.applied_on == 'category' and rule.categ_id.id in categories))
        if not rules:
            return actual_cost
        rule = max(rules, key=specificity)
        return rule.fixed_price if rule.method == 'fixed' else actual_cost * (1 + rule.markup_percent)


class IcTransferPriceRule(models.Model):
    _name = 'ic.transfer.price.rule'
    _description = 'Inter-Company Transfer Price Rule'
    _order = 'route_id, applied_on desc, id'

    route_id = fields.Many2one('ic.transfer.route', required=True, ondelete='cascade', index=True)
    applied_on = fields.Selection(
        [('all', 'All Products'), ('category', 'Category'), ('product', 'Product')], required=True, default='all')
    product_id = fields.Many2one('product.product', domain="[('is_storable', '=', True)]", ondelete='cascade')
    categ_id = fields.Many2one('product.category', string='Category', ondelete='cascade')
    method = fields.Selection(
        [('markup', 'Markup on Actual Cost'), ('fixed', 'Fixed Price')], required=True, default='markup')
    markup_percent = fields.Float(string='Markup')
    fixed_price = fields.Monetary(help="Per unit of measure of the product.")
    currency_id = fields.Many2one(related='route_id.source_company_id.currency_id')

    @api.constrains('applied_on', 'product_id', 'categ_id', 'method', 'fixed_price', 'markup_percent')
    def _check_rule(self):
        for rule in self:
            if rule.applied_on == 'product' and not rule.product_id:
                raise ValidationError(_("Choose the product this transfer price applies to."))
            if rule.applied_on == 'category' and not rule.categ_id:
                raise ValidationError(_("Choose the category this transfer price applies to."))
            if rule.method == 'fixed' and rule.fixed_price <= 0:
                raise ValidationError(_("A fixed transfer price must be positive."))
            if rule.method == 'markup' and rule.markup_percent <= -1:
                raise ValidationError(_("The markup would make the transfer price negative."))
