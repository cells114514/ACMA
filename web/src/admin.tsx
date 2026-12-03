import {createRoot} from 'react-dom/client';
import {MemoryAdmin} from './MemoryAdmin';
import './style.css';

const root=document.getElementById('root');
if(root)createRoot(root).render(<MemoryAdmin/>);
