"""Multi-frequency inverse fit. Only observation prefixes and roof geometry are inputs."""
import numpy as np
import torch
from scipy.optimize import least_squares
from learning.hotspot import channel_features
from online.policy import SCALE

FS=-20*np.log10(4*np.pi*np.array([700.,2600.,4900.])/299.792458)
LN=np.log(10)/10

def fit_sources(path,values,h):
    ok=np.isfinite(values).all(1)
    p=(path[ok]+.5)*SCALE
    y=values[ok]-FS
    # Initial basis, not hard spatial bounds: all four centres can move across the domain.
    prior_z=np.clip(np.percentile(h,90)+6,16,31)
    prior=np.array([[prior_z,j,k] for j in [37.,113.] for k in [37.,113.]])
    lower=np.tile([8,0,0,-5,-5,-5],4)
    upper=np.tile([42,150,150,46,46,46],4)
    reliability=np.clip((p[:,0]-12)/17,.15,1.)[:,None]
    # Allow a broad common height prior for rooftop sites. Weak regularization on power.
    def solve(init,correction):
        def compute(param,grad=False):
            sites=param.reshape(4,6)
            delta=p[:,None]-sites[None,:,:3]
            dist2=(delta**2).sum(2)+1.4
            power=np.exp((sites[None,:,3:]+correction)*LN)/dist2[:,:,None]
            total=power.sum(1)
            diff=np.log(total)/LN-y
            imp=reliability*np.where(diff>0,.7,1.)
            if not grad:
                return np.r_[(imp*diff).ravel(),(sites[:,0]-prior_z)/3,(sites[:,3:].ravel()-22)/28]
            frac=(power/total[:,None,:]).transpose(0,2,1)
            jac=np.empty((len(p),3,4,6))
            jac[:,:,:,:3]=2/LN*(delta/dist2[:,:,None])[:,None]
            jac[:,:,:,3:]=np.eye(3)[None,:,None]
            jac*=frac[:,:,:,None]*imp[:,:,None,None]
            return np.vstack([jac.reshape(-1,24),np.eye(24)[::6]/3,np.eye(24)[np.arange(24)%6>=3]/28])
        return least_squares(compute,init.flatten(),jac=lambda x:compute(x,True),bounds=(lower,upper),
                             loss='cauchy',f_scale=1.35,max_nfev=70)
    rng=np.random.default_rng(612)
    nearest=p[np.argmax(y-y.mean(0),axis=0)]
    starts=[]
    for j in range(5):
        centres=prior.copy()
        if j%2:centres[:3,1:]=nearest[:,1:]
        if j:centres[:,1:]=np.clip(centres[:,1:]+rng.normal(0,14,(4,2)),1,149)
        starts.append(np.column_stack([centres,rng.uniform(20,32,(4,3))]))
    best=min([solve(t,0) for t in starts],key=lambda o:o.cost)
    return best.x.reshape(4,6)

@torch.no_grad()
def physics(path,values,model,grid,h):
    sites=fit_sources(path,values,h)
    geo=torch.as_tensor(h,device='cuda',dtype=torch.float32)
    watts=torch.zeros((len(grid),3),device='cuda')
    for site in sites:
        source=torch.tensor(site[:3],device='cuda',dtype=torch.float32)
        power=torch.tensor(site[3:]+FS,device='cuda',dtype=torch.float32)
        for start in range(0,len(grid),32768):
            q=grid[start:start+32768,:3]
            f,loss=channel_features(q,source.expand_as(q),geo)
            correction=model(f)
            watts[start:start+len(q)]+=torch.exp((power+correction+loss[:,None])*LN)
    return torch.log(watts)/LN
