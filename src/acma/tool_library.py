"""Bounded, on-demand tool documentation. Loading never executes a tool."""
from collections import OrderedDict
import copy
from .p2_desktop_agent import tool_definitions


class ToolLibrary:
    def __init__(self, capacity=8):
        self.definitions={t['name']:copy.deepcopy(t) for t in tool_definitions() if t['name']!='set_value'}
        from .vm_tools import definitions
        self.definitions.update({t['name']:t for t in definitions()})
        from .guest_commands import definitions as command_definitions
        self.definitions.update({t['name']:t for t in command_definitions(self.definitions['run_command']['parameters'])})
        self.capacity=capacity
        self.loaded=OrderedDict()
        self.first_loaded={}
        self.last_response=None

    def catalog(self):
        return [{'name':name,'description':tool.get('description','').split('。',1)[0][:120]+'。'}
                for name,tool in self.definitions.items()]

    def describe(self,name):
        if name not in self.definitions:raise ValueError('Tool is not registered')
        already=name in self.loaded
        self.first_loaded.setdefault(name,len(self.first_loaded))
        self.loaded.pop(name,None);self.loaded[name]=None
        evicted=[]
        while len(self.loaded)>self.capacity:evicted.append(self.loaded.popitem(last=False)[0])
        self.last_response={'tool':name,'status':'already_loaded' if already else 'loaded',
                            'evicted_documentation':evicted,'action_dispatched':False,
                            'references_invalidated':False,
                            'instruction':'完整说明与参数已在loaded_tool_documentation及response_schema中；下一步可调用工具，不需再次请求同一说明。'}
        return {**self.last_response,**copy.deepcopy(self.definitions[name])}

    def touch(self,name):
        if name in self.loaded:self.loaded.move_to_end(name)

    def active(self):
        return [copy.deepcopy(self.definitions[name]) for name in sorted(self.loaded,key=self.first_loaded.get) if name not in {'finish','ask_human'}]
