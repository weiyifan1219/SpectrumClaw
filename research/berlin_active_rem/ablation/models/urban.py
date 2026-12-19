import torch
import numpy as np
from scipy.ndimage import maximum_filter
from dataset.build import block
from learning.mapper import Mapper,xyz

def features(d,points):
    roof=maximum_filter(np.load(d/'geo.npz')['H'],size=9)
    return np.column_stack([xyz(points),roof[tuple(points[:,1:].T)]]).astype('f')

def cache():
    rng=np.random.default_rng(127)
    inputs=[];targets=[]
    for i in range(5):
        d,s=block(i)
        neighbors=[s.graph[j].indices for j in range(len(s.nodes))]
        paths=[]
        for _ in range(128):
            u=int(rng.integers(len(s.nodes)));p=[u];seen={u}
            while len(p)<116:
                legal=[v for v in neighbors[u] if v not in seen]
                if not legal:break
                u=legal[rng.integers(len(legal))]
                p.append(u);seen.add(u)
            if len(p)==116:paths.append(p)
        assert len(paths)>=16
        coords=features(d,s.nodes)
        for f in sorted(d.glob('map*.npz')):
            a=np.load(f);rss=a['rss_dbm']
            sites=np.column_stack([coords,rss[:,*s.nodes.T].T])
            inputs.append(sites[np.array(paths)[rng.choice(len(paths),32)]])
            valid=a['valid_mask']
            valid[tuple(s.nodes.T)]=False
            q=np.argwhere(valid)
            q=q[rng.choice(len(q),8192,False)]
            targets.append(np.column_stack([features(d,q),rss[:,*q.T].T]))
        print(i,len(inputs),flush=True)
    assert len(inputs)==80
    return [torch.tensor(np.stack(x),device='cuda') for x in (inputs,targets)]

def train():
    torch.manual_seed(127)
    src,tgt=cache()
    model=Mapper(urban=True).cuda()
    opt=torch.optim.AdamW(model.parameters(),lr=.002)
    best=1e6
    def batch(n,valid=False):
        b=24
        i=torch.randint(64,80,(b,),device='cuda') if valid else torch.randint(64,(b,),device='cuda')
        path=src[i,torch.randint(32,(b,),device='cuda'),:n]
        target=tgt[i[:,None],torch.randint(8192,(b,96),device='cuda')]
        pred,s=model(path[:,:,:4],path[:,:,4:],target[:,:,:4])
        e=(pred-target[:,:,4:]).abs().mean(-1)
        return (e/s+s.log()+.08*e).mean(),e.mean(),(pred-target[:,:,4:]).square().mean()
    for step in range(1,3201):
        loss,_,_=batch([21,43,64,85,107][step%5])
        opt.zero_grad();loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(),2)
        opt.step()
        if step%200==0 or step==1:
            with torch.no_grad(),torch.random.fork_rng():
                torch.manual_seed(44)
                val=torch.stack([torch.stack(batch(n,True)) for n in [23,45,68,91,113]*4]).mean(0)
                print(step,'val loss MAE RMSE',*val[:2].tolist(),val[2].sqrt().item(),flush=True)
                if val[0]<best:
                    best=val[0].item()
                    torch.save(model.state_dict(),'checkpoints/urban.pt')

def frozen(device='cpu'):
    model=Mapper(urban=True)
    model.load_state_dict(torch.load('checkpoints/urban.pt',map_location='cpu',weights_only=True))
    return model.to(device).eval().requires_grad_(False)
if __name__=='__main__':train()
