"""
AI-Powered Network Switch/Router Troubleshooting System
Learns from device configurations and provides intelligent diagnostics
"""

import contextlib
import json
import logging
import re
from typing import Dict, List, Optional, Any, Tuple
from pathlib import Path
import sqlite3
from datetime import datetime
import uuid

logger = logging.getLogger(__name__)


class NetworkConfigParser:
    """Parse network device configurations (Juniper, Cisco, etc.)"""
    
    @staticmethod
    def parse_juniper_config(config_text: str) -> Dict[str, Any]:
        """Parse Juniper configuration into structured format"""
        config = {
            "vendor": "juniper",
            "interfaces": {},
            "protocols": {},
            "routing_options": {},
            "vlans": {},
            "system": {}
        }
        
        lines = config_text.split('\n')
        current_section = None
        current_interface = None
        indent_level = 0
        
        for line in lines:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            
            # Detect section headers
            if line.startswith('interfaces {'):
                current_section = 'interfaces'
                continue
            elif line.startswith('protocols {'):
                current_section = 'protocols'
                continue
            elif line.startswith('routing-options {'):
                current_section = 'routing_options'
                continue
            elif line.startswith('vlans {'):
                current_section = 'vlans'
                continue
            elif line.startswith('system {'):
                current_section = 'system'
                continue
            
            # Parse interface configuration
            if current_section == 'interfaces':
                if re.match(r'^\w+-\d+/\d+/\d+', line) or line.startswith('lo0'):
                    # Interface name
                    iface_name = line.split()[0].rstrip(' {')
                    current_interface = iface_name
                    config['interfaces'][iface_name] = {
                        "name": iface_name,
                        "unit": {},
                        "description": "",
                        "mtu": None,
                        "speed": None
                    }
                elif current_interface:
                    if 'unit' in line:
                        unit_match = re.search(r'unit (\d+)', line)
                        if unit_match:
                            unit_num = unit_match.group(1)
                            config['interfaces'][current_interface]['unit'][unit_num] = {}
                    elif 'description' in line:
                        desc = line.split('description')[1].strip().strip('"')
                        config['interfaces'][current_interface]['description'] = desc
                    elif 'mtu' in line:
                        mtu_match = re.search(r'mtu (\d+)', line)
                        if mtu_match:
                            config['interfaces'][current_interface]['mtu'] = int(mtu_match.group(1))
                    elif 'family inet' in line or 'family inet6' in line:
                        # IP address configuration
                        pass  # Can be extended
            
            # Parse protocols
            elif current_section == 'protocols':
                if 'ospf' in line.lower():
                    config['protocols']['ospf'] = config['protocols'].get('ospf', {})
                elif 'isis' in line.lower():
                    config['protocols']['isis'] = config['protocols'].get('isis', {})
                elif 'bgp' in line.lower():
                    config['protocols']['bgp'] = config['protocols'].get('bgp', {})
        
        return config
    
    @staticmethod
    def parse_cisco_config(config_text: str) -> Dict[str, Any]:
        """Parse Cisco IOS/IOS-XE configuration into structured format"""
        config = {
            "vendor": "cisco",
            "interfaces": {},
            "protocols": {},
            "vlans": {}
        }
        
        lines = config_text.split('\n')
        current_interface = None
        
        for line in lines:
            line = line.strip()
            if not line or line.startswith('!'):
                continue
            
            # Interface configuration
            if line.startswith('interface '):
                iface_name = line.split()[1]
                current_interface = iface_name
                config['interfaces'][iface_name] = {
                    "name": iface_name,
                    "description": "",
                    "ip_address": None,
                    "shutdown": False
                }
            elif current_interface:
                if line.startswith('description '):
                    config['interfaces'][current_interface]['description'] = line.split('description', 1)[1].strip()
                elif line.startswith('ip address '):
                    ip_parts = line.split()[2:4]
                    config['interfaces'][current_interface]['ip_address'] = f"{ip_parts[0]}/{ip_parts[1]}"
                elif line == 'shutdown':
                    config['interfaces'][current_interface]['shutdown'] = True
            
            # Protocol configuration
            if 'router ospf' in line.lower():
                config['protocols']['ospf'] = config['protocols'].get('ospf', {})
            elif 'router bgp' in line.lower():
                config['protocols']['bgp'] = config['protocols'].get('bgp', {})
        
        return config
    
    @staticmethod
    def detect_vendor(config_text: str) -> str:
        """Auto-detect configuration vendor"""
        config_lower = config_text.lower()
        if 'juniper' in config_lower or 'set' in config_lower[:100] or 'interfaces {' in config_lower:
            return 'juniper'
        elif 'cisco' in config_lower or 'interface ' in config_lower[:100]:
            return 'cisco'
        elif 'frr' in config_lower or 'vtysh' in config_lower:
            return 'frr'
        elif 'sonic' in config_lower or 'show interfaces status' in config_lower or 'config interface' in config_lower:
            return 'sonic'
        return 'unknown'
    
    @staticmethod
    def parse_config(config_text: str, vendor: Optional[str] = None) -> Dict[str, Any]:
        """Parse configuration with auto-detection"""
        if not vendor:
            vendor = NetworkConfigParser.detect_vendor(config_text)
        
        if vendor == 'juniper':
            return NetworkConfigParser.parse_juniper_config(config_text)
        elif vendor == 'cisco':
            return NetworkConfigParser.parse_cisco_config(config_text)
        else:
            logger.warning(f"Unknown vendor: {vendor}, returning raw config")
            return {"vendor": vendor, "raw": config_text}


class ConfigKnowledgeBase:
    """Knowledge base that learns from device configurations"""
    
    def __init__(self, db_path: str = "/opt/OSTG/ai_knowledge_base.db"):
        self.db_path = db_path
        self._init_database()
    
    def _init_database(self):
        """Initialize knowledge base database"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # Configurations table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS device_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT,
                device_name TEXT,
                vendor TEXT,
                config_text TEXT,
                parsed_config TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Troubleshooting cases table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS troubleshooting_cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT,
                symptoms TEXT,
                root_cause TEXT,
                solution TEXT,
                config_snapshot TEXT,
                resolved BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                resolved_at TIMESTAMP
            )
        """)
        
        # Patterns table (learned from configs)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS config_patterns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern_type TEXT,
                pattern_data TEXT,
                frequency INTEGER DEFAULT 1,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        conn.commit()
        conn.close()
    
    def add_config(self, device_id: str, device_name: str, config_text: str, vendor: Optional[str] = None):
        """Add device configuration to knowledge base"""
        parser = NetworkConfigParser()
        parsed = parser.parse_config(config_text, vendor)
        
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # Check if config exists
        cursor.execute("SELECT id FROM device_configs WHERE device_id = ?", (device_id,))
        existing = cursor.fetchone()
        
        if existing:
            # Update existing
            cursor.execute("""
                UPDATE device_configs 
                SET config_text = ?, parsed_config = ?, vendor = ?, updated_at = CURRENT_TIMESTAMP
                WHERE device_id = ?
            """, (config_text, json.dumps(parsed), parsed.get('vendor', 'unknown'), device_id))
        else:
            # Insert new
            cursor.execute("""
                INSERT INTO device_configs (device_id, device_name, vendor, config_text, parsed_config)
                VALUES (?, ?, ?, ?, ?)
            """, (device_id, device_name, parsed.get('vendor', 'unknown'), config_text, json.dumps(parsed)))
        
        # Extract and store patterns
        self._extract_patterns(parsed, cursor)
        
        conn.commit()
        conn.close()
        logger.info(f"Added configuration for device {device_id} to knowledge base")
    
    def _extract_patterns(self, parsed_config: Dict, cursor):
        """Extract common patterns from configuration"""
        # Extract interface patterns
        if 'interfaces' in parsed_config:
            for iface_name, iface_config in parsed_config['interfaces'].items():
                pattern_type = f"interface_{iface_name.split('-')[0] if '-' in iface_name else 'unknown'}"
                pattern_data = json.dumps({
                    "type": "interface",
                    "name_pattern": iface_name,
                    "has_mtu": iface_config.get('mtu') is not None,
                    "has_description": bool(iface_config.get('description'))
                })
                self._update_pattern(cursor, pattern_type, pattern_data)
        
        # Extract protocol patterns
        if 'protocols' in parsed_config:
            for proto_name in parsed_config['protocols'].keys():
                pattern_type = f"protocol_{proto_name}"
                pattern_data = json.dumps({"type": "protocol", "name": proto_name})
                self._update_pattern(cursor, pattern_type, pattern_data)
    
    def _update_pattern(self, cursor, pattern_type: str, pattern_data: str):
        """Update or insert pattern"""
        cursor.execute("SELECT id, frequency FROM config_patterns WHERE pattern_type = ? AND pattern_data = ?",
                      (pattern_type, pattern_data))
        existing = cursor.fetchone()
        
        if existing:
            cursor.execute("""
                UPDATE config_patterns 
                SET frequency = frequency + 1, last_seen = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (existing[0],))
        else:
            cursor.execute("""
                INSERT INTO config_patterns (pattern_type, pattern_data, frequency)
                VALUES (?, ?, 1)
            """, (pattern_type, pattern_data))
    
    def add_troubleshooting_case(self, device_id: str, symptoms: Dict, root_cause: str, 
                                 solution: str, config_snapshot: Optional[Dict] = None):
        """Add a troubleshooting case to learn from"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute("""
            INSERT INTO troubleshooting_cases (device_id, symptoms, root_cause, solution, config_snapshot,
                                               resolved, resolved_at)
            VALUES (?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP)
        """, (device_id, json.dumps(symptoms), root_cause, solution, 
              json.dumps(config_snapshot) if config_snapshot else None))
        
        conn.commit()
        conn.close()
        logger.info(f"Added troubleshooting case for device {device_id}")
    
    def find_similar_cases(self, symptoms: Dict, limit: int = 5) -> List[Dict]:
        """Solved cases with at least one of these symptoms, those with the
        most of them first"""
        wanted = {k for k, v in symptoms.items() if v and k != "description"}
        if not wanted:
            return []
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("""
                SELECT symptoms, root_cause, solution FROM troubleshooting_cases
                WHERE resolved = 1 ORDER BY resolved_at DESC, id DESC LIMIT 500
            """).fetchall()
        found = []
        for said, root_cause, solution in rows:
            said = json.loads(said or "{}")
            same = len(wanted & {k for k, v in said.items() if v})
            if same:
                found.append((same, {"symptoms": said, "root_cause": root_cause, "solution": solution,
                                     "resolved": True}))
        found.sort(key=lambda x: -x[0])
        return [case for _same, case in found[:limit]]

    def solved_for(self, device_id: str, limit: int = 3) -> List[Dict[str, str]]:
        """What helped this device before, the last one first"""
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("""
                SELECT root_cause, solution, resolved_at FROM troubleshooting_cases
                WHERE resolved = 1 AND device_id = ? ORDER BY resolved_at DESC, id DESC LIMIT ?
            """, (device_id, limit)).fetchall()
        return [{"root_cause": cause, "solution": solution, "when": when} for cause, solution, when in rows]

    def get_device_config(self, device_id: str) -> Optional[Dict]:
        """Get stored configuration for a device"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute("SELECT parsed_config FROM device_configs WHERE device_id = ?", (device_id,))
        row = cursor.fetchone()
        conn.close()
        
        if row:
            return json.loads(row[0])
        return None


def import_device_configs_from_ostg(knowledge_base: Optional[ConfigKnowledgeBase] = None) -> int:
    """Take the configurations of the devices of this server; how many"""
    kb = knowledge_base or ConfigKnowledgeBase()
    taken = 0
    
    try:
        from utils.device_database import DeviceDatabase
        device_db = DeviceDatabase()
        
        # Get all devices
        devices = device_db.get_all_devices()
        
        for device in devices:
            device_id = device.get('device_id')
            device_name = device.get('Device Name', device.get('device_name', ''))
            
            # Build config from device data
            config_parts = []
            
            # Interface config
            if device.get('interface'):
                config_parts.append(f"interface {device['interface']}")
                if device.get('ipv4_address'):
                    config_parts.append(f"  ip address {device['ipv4_address']}/{device.get('ipv4_mask', '24')}")
            
            # Protocol configs
            if device.get('bgp_config'):
                config_parts.append("\n# BGP Configuration")
                config_parts.append(json.dumps(device['bgp_config'], indent=2))
            
            if device.get('ospf_config'):
                config_parts.append("\n# OSPF Configuration")
                config_parts.append(json.dumps(device['ospf_config'], indent=2))
            
            if device.get('isis_config'):
                config_parts.append("\n# ISIS Configuration")
                config_parts.append(json.dumps(device['isis_config'], indent=2))
            
            config_text = "\n".join(config_parts)
            
            if config_text.strip():
                kb.add_config(device_id, device_name, config_text, vendor='ostg')
                taken += 1
    except Exception as e:
        logger.error(f"Failed to import device configs: {e}")
        raise
    return taken
