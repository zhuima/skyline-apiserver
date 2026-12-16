from setuptools import setup

setup(name='site-redfish-inspection', version='1.0.0',
      py_modules=['site_redfish_inspection'],
      entry_points={'ironic.hardware.interfaces.inspect': [
          'redfish-summary = site_redfish_inspection:SummaryInspect',
      ]})
