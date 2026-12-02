"""Gaussian record density on regular grids, with a uniform approximation bound."""
import math

import numpy as np
from scipy.ndimage import convolve1d
from scipy.signal import fftconvolve

from _budget import require


_ORDER = 16
_HALF = _ORDER//2
_OFFSETS = np.arange(1-_HALF, _HALF+1)
_NODES = np.arange(_ORDER)
# Product of the differences from the other interpolation nodes.
_DENOMINATORS = np.array([math.prod(j-k for k in range(_ORDER) if k != j) for j in range(_ORDER)])
_CUTOFF = 9
_TAIL = math.exp(-.5*_CUTOFF**2)
# Gaussian derivative bound (15!!), divided by 16!, times the maximum
# product of distances to the 16 centered nodes for a point within one cell.
_INTERPOLATION_CONSTANT = math.prod(range(1, _ORDER, 2))/math.factorial(_ORDER)*math.prod(
    (i+.5)**2 for i in range(_HALF))
_SCATTER_CELLS = 1 << 17


def _gaussian(delta):
    with np.errstate(over='ignore', under='ignore'):
        return np.exp(-.5*np.square(delta))


def _direct(points, centers, bandwidth, shape):
    """Exact separable sum in bounded source batches."""
    h, w = shape
    x, y = centers
    values = np.zeros(shape)
    batch = max(1, _SCATTER_CELLS//(w+h))
    with np.errstate(over='ignore'):
        for start in range(0, len(points), batch):
            part = points[start:start+batch]
            gx = _gaussian((x-part[:, 0, None])/bandwidth)
            gy = _gaussian((y-part[:, 1, None])/bandwidth)
            values += gy.T @ gx
    return values


def _local(points, centers, origin, resolution, bandwidth, shape):
    """Scatter exact Gaussian samples in a bounded rectangle around each point."""
    h, w = shape
    x, y = centers
    # Each point has at most (2*37+1)^2 candidates in this path, even for a huge grid.
    radius = math.ceil(_CUTOFF*(bandwidth/resolution))+1
    x_offsets = np.arange(-min(radius, w-1), min(radius, w-1)+1)
    y_offsets = np.arange(-min(radius, h-1), min(radius, h-1)+1)
    batch = max(1, _SCATTER_CELLS//(len(x_offsets)*len(y_offsets)))
    values = np.zeros(shape)
    xmin, ymax = origin
    for start in range(0, len(points), batch):
        part = points[start:start+batch]
        base_x = np.clip(np.floor((part[:, 0]-xmin)/resolution-.5), 0, w-1).astype(np.intp)
        base_y = np.clip(np.floor((ymax-part[:, 1])/resolution-.5), 0, h-1).astype(np.intp)
        cols = base_x[:, None]+x_offsets
        rows = base_y[:, None]+y_offsets
        valid_x = (cols >= 0) & (cols < w)
        valid_y = (rows >= 0) & (rows < h)
        with np.errstate(over='ignore'):
            gx = _gaussian((x[np.clip(cols, 0, w-1)]-part[:, 0, None])/bandwidth)
            gy = _gaussian((y[np.clip(rows, 0, h-1)]-part[:, 1, None])/bandwidth)
        valid = valid_y[:, :, None] & valid_x[:, None, :]
        cells = rows[:, :, None]*w+cols[:, None, :]
        np.add.at(values.ravel(), cells[valid], (gy[:, :, None]*gx[:, None, :])[valid])
    return values


def _interpolation_nodes(positions, size, padding, ratio):
    if padding == 0:
        cells = np.broadcast_to(np.arange(size), (len(positions), size))
        return cells, _gaussian((cells-positions[:, None])*ratio)
    base = np.floor(positions)
    delta = (positions-base)[:, None]-_OFFSETS
    # Prefix/suffix products also handle sources exactly on interpolation nodes.
    left = np.cumprod(delta, axis=1)
    right = np.cumprod(delta[:, ::-1], axis=1)[:, ::-1]
    weights = np.ones_like(delta)
    weights[:, 1:] = left[:, :-1]
    weights[:, :-1] *= right[:, 1:]
    weights /= _DENOMINATORS
    return base.astype(np.intp)[:, None]+_OFFSETS+padding, weights


def _gridded(points, origin, resolution, ratio, shape, padding):
    """High-order separable source interpolation, followed by Gaussian convolutions."""
    h, w = shape
    py, px = padding
    height, width = h+2*py, w+2*px
    binned = np.zeros((height, width))
    xmin, ymax = origin
    batch = _SCATTER_CELLS//(_ORDER*_ORDER)
    for start in range(0, len(points), batch):
        part = points[start:start+batch]
        cols, gx = _interpolation_nodes((part[:, 0]-xmin)/resolution-.5, w, px, ratio)
        rows, gy = _interpolation_nodes((ymax-part[:, 1])/resolution-.5, h, py, ratio)
        cells = rows[:, :, None]*width+cols[:, None, :]
        np.add.at(binned.ravel(), cells.ravel(), (gy[:, :, None]*gx[:, None, :]).ravel())

    for axis, (size, pad) in enumerate(zip(binned.shape, padding)):
        if pad == 0:
            continue
        radius = min(size-1, math.ceil(_CUTOFF/ratio)) if (size-1)*ratio > _CUTOFF else size-1
        kernel = _gaussian(np.arange(-radius, radius+1)*ratio)
        if radius <= 32:
            binned = convolve1d(binned, kernel, axis=axis, mode='constant', cval=0.)
        else:
            binned = fftconvolve(binned, kernel[:, None] if axis == 0 else kernel[None, :],
                                 axes=axis, mode='same')
    return np.maximum(binned[py:py+h, px:px+w], 0.)


def gaussian_grid(points, xmin, ymax, resolution, bandwidth, shape, source):
    """Return records/km², the algorithm used and the real-arithmetic normalized bound."""
    h, w = shape
    origin = xmin, ymax
    x = xmin+(np.arange(w)+.5)*resolution
    y = ymax-(np.arange(h)+.5)*resolution
    band_cells = bandwidth/resolution
    # The interpolation uses grid-relative coordinates. Fall back to the actual
    # float64 cell centers when their coordinate quantization is significant.
    coordinate_error = 16*np.finfo(float).eps*max(abs(x[0]), abs(x[-1]), abs(y[0]), abs(y[-1]))/bandwidth
    resident = 48*len(points)+16*h*w
    if len(points)*h*w <= _SCATTER_CELLS or max(shape) < _ORDER or coordinate_error > 1e-9:
        require(resident+24*max(h+w, _SCATTER_CELLS), basis='decoded_pixels', input=source)
        values = _direct(points, (x, y), bandwidth, shape)
        method, bound = 'direct_separable_sum', 0.
    elif band_cells < 4:
        require(resident+40*_SCATTER_CELLS, basis='decoded_pixels', input=source)
        values = _local(points, (x, y), origin, resolution, bandwidth, shape)
        method, bound = 'local_gaussian_sum', _TAIL
    else:
        ratio = resolution/bandwidth
        padding = tuple(_HALF if dimension >= _ORDER else 0 for dimension in shape)
        cells = (h+2*padding[0])*(w+2*padding[1])
        # FFTs run on one axis at a time. Allow for the longer convolution
        # length, real and transformed buffers, and a scatter batch.
        require(resident+160*cells+24*_SCATTER_CELLS, basis='decoded_pixels', input=source)
        values = _gridded(points, origin, resolution, ratio, shape, padding)
        error_1d = _INTERPOLATION_CONSTANT*ratio**_ORDER
        # The sum of absolute Lagrange weights is below 26 per axis.
        method = 'interpolated_gaussian_convolution'
        bound = error_1d*(2+error_1d)+26**2*_TAIL+coordinate_error
    with np.errstate(over='ignore', under='ignore'):
        peak = float(np.square(np.float64(1000.)/bandwidth)/(2*math.pi))
        values *= peak
    return values, method, bound, peak
