"""
AI Support for External Devices
Handles troubleshooting and testing of external network devices
"""

import logging
from typing import Dict, List, Optional, Any
import requests

logger = logging.getLogger(__name__)


class ExternalDeviceAI:
    """AI support for external network devices"""
    
    def __init__(self, external_device_manager=None):
        self.external_manager = external_device_manager
    
    def diagnose_external_device(self, device_id: str, device_info: Dict, 
                                 symptoms: Dict) -> Dict[str, Any]:
        """
        Diagnose issues on external device
        
        Args:
            device_id: Device identifier
            device_info: Device information from database
            symptoms: Dictionary of symptoms
        
        Returns:
            Diagnosis dictionary
        """
        return self._diagnose_external_device(device_id, device_info, symptoms)

    def _diagnose_external_device(self, device_id: str, device_info: Dict,
                                 symptoms: Dict) -> Dict[str, Any]:
        """Diagnose external device"""
        if not self.external_manager:
            from utils.external_device_manager import ExternalDeviceManager
            self.external_manager = ExternalDeviceManager()
        
        # Get device status
        device_status = self.external_manager.get_device_status(device_id)
        
        # Get interface status
        interfaces = self.external_manager.get_interface_status(device_id)
        
        # Build diagnosis
        diagnosis = {
            "diagnosis": "External device analysis",
            "root_cause": "Unknown",
            "solutions": [],
            "confidence": 0.7,
            "source": "external_device",
            "device_status": device_status,
            "interfaces": interfaces
        }
        
        # Check symptoms
        if symptoms.get("interface_down"):
            down_interfaces = [iface for iface in interfaces if iface.get("status") == "down"]
            if down_interfaces:
                # v0.5.245-followup (audit AI-*): interface dicts vary by vendor
                # (Juniper/SNMP shapes use 'ifDescr' or bare 'ifindex' rather than
                # 'name'); direct ['name'] access blew up with KeyError. Fall back
                # through the common shapes to a synthetic "if<index>" label.
                def _iface_label(i):
                    return (
                        i.get('name')
                        or i.get('ifname')
                        or i.get('ifDescr')
                        or f"if{i.get('ifindex', '?')}"
                    )
                diagnosis["root_cause"] = f"Interface(s) down: {', '.join(_iface_label(i) for i in down_interfaces)}"
                diagnosis["solutions"] = [
                    "Check physical cable connections",
                    "Verify interface is not administratively shut down",
                    f"Check interface status: 'show interfaces' (vendor-specific)"
                ]
                diagnosis["confidence"] = 0.9
        
        if not device_status.get("reachable"):
            diagnosis["root_cause"] = "Device is not reachable"
            diagnosis["solutions"] = [
                "Check network connectivity",
                "Verify device IP address",
                "Check firewall rules",
                "Verify device is powered on"
            ]
            diagnosis["confidence"] = 0.95
        
        # Get device configuration for context
        config = self.external_manager.get_configuration(device_id)
        if config:
            diagnosis["config_available"] = True
            # Could parse config for more detailed diagnosis
        
        return diagnosis
