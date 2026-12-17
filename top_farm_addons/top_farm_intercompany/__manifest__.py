{
    'name': 'Top Farm Inter-Company Transfers & Management Reporting',
    'version': '20.0.1.1.0',
    'category': 'Inventory/Inventory',
    'summary': 'Stock transfers between companies or branches at actual cost, with a management transfer price kept off the ledger',
    'description': """
Inter-company / inter-branch stock transfers
============================================
- Request, transfer price approval, dispatch, receipt. Works between two companies, between two branches of one
  company, and between two warehouses of the same company.
- Statutory ledger at actual cost: the source credits stock and debits the transit account, the destination does
  the opposite for exactly the same amount. No sale, no purchase, no VAT, no profit and loss.
- The management transfer price and the internal margin are tracked apart and never touch accounting.
- Partial dispatch and receipt, returns on the original basis, transit shortages returned or written off.
- Divisional management P&L per business unit whose total always reconciles to the statutory profit through an
  elimination column.
- Transfer Price columns next to the actual cost in the Top Farm reports: Feed Consumption Analysis, Flock Lifetime
  Profitability, Pre-Laying Flock Investment and Broiler Lifecycle Investment.
    """,
    'author': 'Top Farm ERP Team',
    'depends': ['base', 'mail', 'stock', 'stock_account', 'account', 'analytic', 'top_farm_dashboard'],
    'data': [
        'security/intercompany_security.xml',
        'security/ir.access.csv',
        'data/ir_sequence_data.xml',
        'data/business_unit_data.xml',
        'wizard/ic_return_wizard_views.xml',
        'views/ic_stock_transfer_views.xml',
        'views/ic_transfer_route_views.xml',
        'views/stock_views.xml',
        'views/ic_management_report_views.xml',
        'views/farm_dashboard_report_views.xml',
        'views/res_config_settings_views.xml',
        'views/intercompany_menus.xml',
    ],
    'installable': True,
    'application': True,
    'license': 'LGPL-3',
}
